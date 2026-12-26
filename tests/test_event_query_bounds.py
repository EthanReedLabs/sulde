"""Same MCP assertions on the frozen baseline and candidate; no production data."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(os.environ.get('SULDE_QUERY_TEST_ROOT', Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / 'scripts/kb'))
import event_observer as observer

NOW = '2026-10-25T00:00:00Z'


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')


def advisory_row(index=0):
    return {
        'schema': 'sulde-advice-observation-v1',
        'time_ns': 1761350400000000000 + index,
        'event': 'PreToolUse',
        'signals': [],
        'authorizing': False,
        'effect_verified': False,
        'human_approval_observed': False,
        'callback_status': 'not_applicable',
    }


class QueryCase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / 'kb'
        self.home.mkdir()
        self.server = runpy.run_path(str(ROOT / 'tools/kb-mcp/server.py'))
        self.call = self.server['event_observe']
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(self.call.__globals__, {'kb_home': lambda: self.home}).start()

    def query(self, **kwargs):
        reply = self.call({'include_events': True, 'limit': 12, **kwargs})
        self.assertFalse(reply.get('isError'), reply)
        return json.loads(reply['content'][0]['text'])


class NormalTests(QueryCase):
    def test_filtered_normal_matches_full_truth_and_preserves_source(self):
        path = self.home / 'notify-log.jsonl'
        write(path, [{'ts': NOW, 'cwd': '/fixture/a', 'message': 'private'},
                     {'ts': NOW, 'cwd': '/fixture/b', 'message': 'private-other'}])
        before = path.read_bytes()
        correlation = {'workspace_id': observer.workspace_identifier('/fixture/a')}
        expected = observer.collect_snapshot(self.home, use_cache=False, correlations=correlation)
        actual = self.query(correlation=correlation)
        self.assertEqual(actual['events'], expected['events'])
        self.assertEqual(actual['summary']['events_total'], 1)
        self.assertNotIn('private-other', json.dumps(actual))
        self.assertEqual(path.read_bytes(), before)

    def test_disabled_privacy_stays_disabled(self):
        observer._privacy.set_mode(self.home, 'disabled')
        result = self.query()
        self.assertFalse(result['privacy']['observationEnabled'])
        self.assertEqual(result['events'], [])


class RepairTests(QueryCase):
    def test_small_query_has_bounded_full_response(self):
        for n in range(440):
            write(self.home / f'advisory/observations.{n:04d}.jsonl', [advisory_row(n)])
        result = self.query(correlation={'workspace_id': 'a' * 64})
        self.assertEqual(result['events'], [])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 32768)

    def test_filtered_query_does_not_adopt_unattributed_global_errors(self):
        write(self.home / 'advisory/observations.jsonl', [{'schema': 'future-advice-v99', 'time_ns': 1761350400000000000}])
        result = self.query(correlation={'workspace_id': 'a' * 64})
        self.assertEqual(result['summary']['events_total'], 0)
        self.assertIsNone(result['summary']['contract_healthy'])
        self.assertEqual(result['diagnostics']['historical_contract_violations'], 1)

    def test_settlement_outside_filter_remains_in_global_diagnostics(self):
        write(self.home / 'advisory/observations.jsonl', [{'schema': 'future-advice-v99', 'time_ns': 1761350400000000000}])
        old = observer.collect_snapshot(self.home, use_cache=False)
        fingerprint = old['sources'][0]['violation_fingerprints'][0]
        write(self.home / 'projections/event-settlements.jsonl', [{
            'schema': 'sulde-observation-settlement-v1', 'at': NOW,
            'outcome': 'superseded', 'original_category': 'unsupported',
            'target_fingerprint': fingerprint, 'actor': 'human'}])
        result = self.query(correlation={'workspace_id': 'a' * 64})
        diagnostics = result.get('diagnostics', result['summary'])
        self.assertEqual(diagnostics['historical_contract_violations'], 1)
        self.assertEqual(diagnostics['settled_contract_violations'], 1)
        self.assertEqual(diagnostics['contract_violations'], 0)

    def test_cache_ceiling_does_not_repeat_unchanged_replay(self):
        for n in range(60):
            write(self.home / f'advisory/observations.{n:04d}.jsonl', [advisory_row(i) for i in range(6)])
        # Fault injection at the existing storage budget, not a replaced adapter.
        legacy_cache = self.server['event_observer']._projection_cache
        with ExitStack() as stack:
            for namespace in (observer._projection_cache, legacy_cache):
                stack.enter_context(mock.patch.dict(namespace.write_cache.__globals__, {'MAX_CACHE_BYTES': 65536}))
            first = self.query()
            second = self.query()
        self.assertEqual(first['events'], second['events'])
        self.assertEqual(first['summary']['events_total'], 360)
        self.assertEqual(second['projectionCache']['sourcesRebuilt'], 0)


if __name__ == '__main__':
    unittest.main()
