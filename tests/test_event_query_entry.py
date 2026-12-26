"""Actual CLI and newline stdio MCP entry checks with isolated state."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tests.test_kb_mcp_entry import create_venv, minimal_environment

ROOT = Path(__file__).resolve().parents[1]


class EntryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / 'kb'
        self.home.mkdir()
        self.python = create_venv(self.home)
        self.environment = {**minimal_environment(self.home), 'SULDE_MCP_OBSERVE_INITIALIZE': '0'}
        self.source = self.home / 'notify-log.jsonl'
        self.raw = b'{"ts":"2026-10-25T00:00:00Z","message":"not-for-output"}\n'
        self.source.write_bytes(self.raw)

    def run_entry(self, relative, *args, input_text=None, build=False):
        environment = {**self.environment, 'PATH': os.environ.get('PATH', os.defpath)} if build else self.environment
        result = subprocess.run([str(self.python), '-B', str(ROOT / relative), *args],
                                env=environment, input=input_text, capture_output=True,
                                text=True, encoding='utf-8', errors='replace', timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.source.read_bytes(), self.raw)
        return result.stdout

    def test_stdio_mcp_keeps_coverage_and_explicit_details(self):
        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'event_observe',
             'arguments': {'include_events': True, 'limit': 12, 'include_sources': True}}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'event_observe', 'arguments': {}}},
        ]
        output = self.run_entry('scripts/kb/kb-mcp', input_text=''.join(json.dumps(r)+'\n' for r in requests))
        responses = {row['id']: row for row in map(json.loads, output.splitlines())}
        tool = next(t for t in responses[2]['result']['tools'] if t['name'] == 'event_observe')
        self.assertIn('source_offset', tool['inputSchema']['properties'])
        self.assertIn('include_sources', tool['inputSchema']['properties'])
        first = json.loads(responses[3]['result']['content'][0]['text'])
        second = json.loads(responses[4]['result']['content'][0]['text'])
        self.assertEqual(first['summary']['events_total'], 1)
        self.assertEqual(len(first['events']), 1)
        self.assertEqual(len(first['sources']), 1)
        self.assertTrue(first['coverage']['declared_sources_complete'])
        self.assertIn('hook-observer/observations.sqlite3', first['coverage']['not_collected'])
        self.assertEqual(first['diagnostics']['scope'], 'all_processed_sources')
        self.assertEqual(second['summary']['events_total'], 1)
        self.assertEqual(second['projectionCache']['rowsReplayed'], 0)
        self.assertNotIn('sources', second)
        self.assertNotIn('events', second)
        self.assertIn('coverage', second)
        self.assertNotIn('not-for-output', output)
        self.assertLessEqual(len(json.dumps(responses[3]).encode()), 32768)

    def test_cli_summary_events_and_verify_have_distinct_scope(self):
        summary = json.loads(self.run_entry('scripts/kb/event-observer.py', 'summary'))
        events = json.loads(self.run_entry('scripts/kb/event-observer.py', 'events', '--limit', '12', '--include-sources'))
        full = json.loads(self.run_entry('scripts/kb/event-observer.py', 'verify'))
        self.assertEqual(summary['summary']['events_total'], 1)
        self.assertNotIn('events', summary)
        self.assertIn('coverage', summary)
        self.assertEqual(len(events['events']), 1)
        self.assertEqual(events['projectionCache']['rowsReplayed'], 0)
        self.assertTrue(full['summary']['contract_healthy'])
        self.assertNotIn('queryVersion', full)

    def test_non_ascii_events_fit_actual_stdio_wire_budget(self):
        source = self.home / 'advisory' / ('observations.' + '汉' * 40 + '.jsonl')
        source.parent.mkdir(parents=True)
        row = {'schema': 'sulde-advice-observation-v1', 'time_ns': 1761350400_000_000_000,
               'event': 'PreToolUse', 'signals': [], 'authorizing': False,
               'callback_status': 'observed', 'session_sha256': 'a' * 64}
        original = (json.dumps(row) + '\n') * 100
        source.write_text(original, encoding='utf-8')
        requests = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'event_observe',
             'arguments': {'include_events': True}}},
        ]
        output = self.run_entry('scripts/kb/kb-mcp', input_text=''.join(json.dumps(r) + '\n' for r in requests))
        wire = next(line for line in output.splitlines(keepends=True) if json.loads(line)['id'] == 2)
        response = json.loads(wire)
        self.assertFalse(response['result'].get('isError'), response)
        value = json.loads(response['result']['content'][0]['text'])
        self.assertEqual(value['summary']['events_total'], 101)
        self.assertTrue(value['coverage']['events_truncated'])
        self.assertTrue(value['events'])
        self.assertLessEqual(len(wire.encode('utf-8')), 32768)
        self.assertEqual(source.read_text(encoding='utf-8'), original)

    def test_invalid_query_flags_fail_before_cache_creation(self):
        for args in (('events', '--source-offset', '-1'), ('events', '--limit', '0'),
                     ('verify', '--include-sources')):
            result = subprocess.run([str(self.python), '-B', str(ROOT / 'scripts/kb/event-observer.py'), *args],
                                    env=self.environment, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=20)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertFalse((self.home / 'projections').exists())

    def test_both_staged_runtimes_execute_the_query_module(self):
        for host in ('claude', 'codex'):
            with self.subTest(host=host):
                artifact = self.home.parent / ('artifact-' + host)
                self.run_entry('scripts/release/stage_plugin.py', '--target', host, '--output', str(artifact), build=True)
                runtime = artifact if host == 'claude' else artifact / 'plugins/sulde/runtime'
                self.assertEqual((runtime / 'scripts/kb/event_query.py').read_bytes(),
                                 (ROOT / 'scripts/kb/event_query.py').read_bytes())
                output = self.run_entry(str(runtime / 'scripts/kb/event-observer.py'), 'events', '--limit', '12')
                value = json.loads(output)
                self.assertEqual(value['queryVersion'], 1)
                self.assertEqual(value['summary']['events_total'], 1)
                self.assertEqual(len(value['events']), 1)
                self.assertIn('hook-observer/observations.sqlite3', value['coverage']['not_collected'])


if __name__ == '__main__':
    unittest.main()
