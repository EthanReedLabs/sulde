"""Boundary failures exercise real query callbacks and cache recovery."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts/kb'))
import event_observer as observer
import event_query as query

NOW = '2026-10-25T00:00:00Z'
ROW = json.dumps({'ts': NOW, 'cwd': '/fixture/a', 'message': 'private'}).encode() + b'\n'


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / 'kb'
        self.home.mkdir()
        self.source = self.home / 'notify-log.jsonl'
        self.source.write_bytes(ROW)

    def check_truth(self, **kwargs):
        actual = query.collect_query(self.home, limit=12, **kwargs)
        expected = observer.collect_snapshot(self.home, limit=12, use_cache=False,
                                             correlations=kwargs.get('correlations'))
        self.assertEqual(actual['events'], expected['events'])
        for key in query.summary.TOTALS:
            self.assertEqual(actual['summary'][key], expected['summary'][key], key)
        self.assertEqual(actual['diagnostics']['historical_contract_violations'],
                         expected['summary']['historical_contract_violations'])
        return actual

    def checkpoint(self):
        return next((self.home / 'projections/event-query-v1').glob('*/*.json'))

    def test_append_rewrite_truncate_remove_restore(self):
        self.check_truth()
        with self.source.open('ab') as f:
            f.write(ROW)
        appended = self.check_truth()
        self.assertEqual(appended['projectionCache']['rowsReplayed'], 1)
        for raw in (ROW.replace(b'/fixture/a', b'/fixture/b'), b'', b'{bad}\n', ROW):
            self.source.write_bytes(raw)
            self.check_truth()
        self.source.unlink()
        self.assertEqual(self.check_truth()['summary']['events_total'], 0)
        self.source.write_bytes(ROW)
        self.check_truth()

    def test_complete_bad_rows_unknown_schema_and_json_are_reused(self):
        self.source.write_bytes(ROW + b'{bad}\n[]\n')
        advisory = self.home / 'advisory/observations.jsonl'
        advisory.parent.mkdir(parents=True)
        advisory.write_text('{"schema":"future-advice-v99","time_ns":1761350400000000000}\n', encoding='utf-8')
        document = self.home / 'self-repair/pending.json'
        document.parent.mkdir(parents=True)
        document.write_text('[]\n', encoding='utf-8')
        self.check_truth()
        with mock.patch.object(observer, '_read_source_from_payload', side_effect=AssertionError('replay')), \
                mock.patch.object(observer, '_parse_source_text', side_effect=AssertionError('replay')):
            hit = query.collect_query(self.home)
        self.assertEqual(hit['projectionCache']['rowsReplayed'], 0)
        self.assertEqual(hit['projectionCache']['sourcesReused'], 3)
        self.assertEqual(hit['diagnostics']['historical_contract_violations'], 3)

    def test_torn_tail_not_sealed_then_recovered_once(self):
        self.check_truth()
        cache = self.checkpoint()
        accepted = cache.read_bytes()
        with self.source.open('ab') as f:
            f.write(b'{"ts":')
        self.check_truth()
        self.assertEqual(cache.read_bytes(), accepted)
        with self.source.open('ab') as f:
            f.write(b'"2026-10-25T00:00:01Z","message":"recovered"}\n')
        recovered = self.check_truth()
        self.assertEqual(recovered['summary']['events_total'], 2)
        self.assertEqual(recovered['projectionCache']['rowsReplayed'], 1)

    def test_valid_unterminated_tail_not_counted_twice(self):
        self.source.write_bytes(ROW + ROW.rstrip(b'\n'))
        self.assertEqual(self.check_truth()['summary']['events_total'], 2)
        with self.source.open('ab') as f:
            f.write(b'\n' + ROW)
        self.assertEqual(self.check_truth()['summary']['events_total'], 3)

    def test_bad_utf8_keeps_checkpoint_without_ghost_events(self):
        self.check_truth()
        cache = self.checkpoint()
        accepted = cache.read_bytes()
        self.source.write_bytes(ROW + b'{"message":"\xe4')
        self.assertEqual(self.check_truth()['summary']['events_total'], 0)
        self.assertEqual(cache.read_bytes(), accepted)
        self.source.write_bytes(ROW + ROW)
        self.assertEqual(self.check_truth()['summary']['events_total'], 2)

    def test_corrupt_checksum_or_view_recovers_from_source(self):
        self.check_truth()
        cache = self.checkpoint()
        original = json.loads(cache.read_text(encoding='utf-8'))
        damaged = json.loads(json.dumps(original))
        record = next(iter(damaged['sources'].values()))
        record['view']['counts']['events_total'] = 999
        cache.write_text(json.dumps(damaged), encoding='utf-8')
        self.assertEqual(self.check_truth()['projectionCache']['entriesDiscarded'], 1)
        cache.write_bytes(b'{bad}')
        self.assertEqual(self.check_truth()['projectionCache']['readStatus'], 'invalid')
        self.assertEqual(self.check_truth()['projectionCache']['sourcesRebuilt'], 0)

    def test_write_failure_remains_observable_and_recovers(self):
        with mock.patch.object(observer._projection_cache.tempfile, 'mkstemp', side_effect=PermissionError('injected')):
            failed = self.check_truth()
        self.assertEqual(failed['projectionCache']['writeStatus'], 'write_failed')
        self.check_truth()
        self.assertEqual(self.check_truth()['projectionCache']['sourcesRebuilt'], 0)

    def test_read_only_projection_does_not_create_cache(self):
        self.check_truth(persist_cache=False)
        self.assertFalse((self.home / 'projections').exists())

    def test_disable_purges_only_query_cache_and_reenable_recovers(self):
        original = self.source.read_bytes()
        self.check_truth()
        checkpoint = self.checkpoint()
        unrelated = checkpoint.parent / 'audit.json'
        unrelated.write_text('preserved', encoding='utf-8')
        observer._privacy.set_mode(self.home, 'disabled')
        self.assertFalse(checkpoint.exists())
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'preserved')
        self.assertEqual(query.collect_query(self.home)['events'], [])
        self.assertEqual(self.source.read_bytes(), original)
        observer._privacy.set_mode(self.home, 'local')
        self.assertEqual(self.check_truth()['summary']['events_total'], 1)

    def test_slot_collision_cannot_reuse_another_project(self):
        with mock.patch.object(query, 'SLOTS', 1):
            for workspace in ('/fixture/a', '/fixture/b', '/fixture/a'):
                result = self.check_truth(correlations={'workspace_id': observer.workspace_identifier(workspace)})
                self.assertEqual(result['summary']['events_total'], int(workspace.endswith('/a')))

    def test_byte_and_row_budget_are_partial_not_empty_success(self):
        for control, value, reason in (('MAX_BYTES', 8, 'read_budget'), ('MAX_ROWS', 0, 'row_budget')):
            with self.subTest(control=control), mock.patch.object(query, control, value):
                result = query.collect_query(self.home)
                self.assertFalse(result['coverage']['declared_sources_complete'])
                self.assertIsNone(result['summary']['contract_healthy'])
                self.assertEqual(result['coverage']['deferred'][reason], 1)
                self.assertEqual(result['coverage']['next_source_offset'], 0)
        self.assertEqual(self.check_truth()['summary']['events_total'], 1)

    def test_source_page_reports_scope_and_does_not_mix_totals(self):
        second = self.home / 'recall-log.jsonl'
        second.write_text('{"ts":"2026-10-25T00:00:00Z","hits":0}\n', encoding='utf-8')
        with mock.patch.object(query, 'MAX_SOURCES', 1):
            first = query.collect_query(self.home)
            page = query.collect_query(self.home, source_offset=first['coverage']['next_source_offset'])
        self.assertFalse(first['coverage']['declared_sources_complete'])
        self.assertFalse(page['coverage']['declared_sources_complete'])
        self.assertEqual(first['coverage']['sources_processed'], 1)
        self.assertEqual(page['coverage']['sources_processed'], 1)
        self.assertNotEqual(first['sourceRevision'], page['sourceRevision'])
        self.assertEqual(first['coverage']['inventory_revision'], page['coverage']['inventory_revision'])

    def test_legacy_intent_ledgers_are_ignored_and_advisory_obeys_byte_budget(self):
        legacy = self.home / 'intent/workspaces/large.interventions.jsonl'
        legacy.parent.mkdir(parents=True)
        raw = json.dumps({'contract_sha256': 'a' * 64, 'padding': 'x' * 1000}).encode() + b'\n'
        legacy.write_bytes(raw)
        # Active query must ignore retired legacy intervention ledgers completely.
        self.assertEqual(self.check_truth()['summary']['events_total'], 1)
        self.assertEqual(legacy.read_bytes(), raw)

        advisory = self.home / 'advisory/observations.jsonl'
        advisory.parent.mkdir(parents=True)
        advisory.write_bytes(
            json.dumps({
                'schema': 'sulde-advice-observation-v1',
                'time_ns': 1761350400000000000,
                'event': 'PreToolUse',
                'signals': ['x' * 200],
                'authorizing': False,
                'effect_verified': False,
                'human_approval_observed': False,
                'callback_status': 'not_applicable',
            }).encode() + b'\n'
        )
        with mock.patch.object(query, 'MAX_BYTES', 64):
            result = query.collect_query(self.home, persist_cache=False)
        self.assertFalse(result['coverage']['declared_sources_complete'])
        self.assertGreaterEqual(result['coverage']['deferred']['read_budget'], 1)

    def test_response_budget_preserves_total_and_discloses_omitted_events(self):
        self.source.write_bytes(ROW * 400)
        result = query.collect_query(self.home, limit=200, include_sources=True)
        framed = {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}]}
        self.assertLessEqual(len(json.dumps(framed, ensure_ascii=False).encode()), query.RESPONSE_BYTES)
        self.assertEqual(result['summary']['events_total'], 400)
        self.assertTrue(result['coverage']['events_truncated'])
        self.assertLess(len(result['events']), 200)
        expected = observer.collect_snapshot(self.home, use_cache=False)['events']
        self.assertEqual(result['events'], sorted(expected, key=lambda e:(e['occurred_at'],e['event_id']))[-len(result['events']):])

    @unittest.skipIf(sys.platform == 'win32', 'symlink privilege is host-specific')
    def test_unsafe_source_does_not_read_target_or_starve_safe_source(self):
        external = self.home.parent / 'outside'
        external.write_bytes(b'private-outside')
        (self.home / 'host-capabilities.jsonl').symlink_to(external)
        result = query.collect_query(self.home)
        self.assertEqual(result['summary']['events_total'], 1)
        self.assertFalse(result['coverage']['declared_sources_complete'])
        self.assertNotIn('private-outside', json.dumps(result))
        self.assertEqual(external.read_bytes(), b'private-outside')

    @unittest.skipIf(sys.platform == 'win32', 'symlink privilege is host-specific')
    def test_unsafe_cache_path_never_writes_outside(self):
        external = self.home.parent / 'outside'
        external.mkdir()
        (self.home / 'projections').symlink_to(external, target_is_directory=True)
        result = query.collect_query(self.home)
        self.assertEqual(result['summary']['events_total'], 1)
        self.assertEqual(list(external.iterdir()), [])

    def test_concurrent_append_is_verified_next_read(self):
        self.check_truth()
        original = observer._read_source_payload
        def append_after_read(source, **kwargs):
            result = original(source, **kwargs)
            with source.path.open('ab') as f:
                f.write(ROW)
            return result
        with mock.patch.object(observer, '_read_source_payload', side_effect=append_after_read):
            earlier = query.collect_query(self.home)
        later = self.check_truth()
        self.assertEqual(earlier['summary']['events_total'], 1)
        self.assertEqual(later['summary']['events_total'], 2)
        self.assertEqual(later['projectionCache']['rowsReplayed'], 1)

    def test_concurrent_writers_publish_whole_checkpoints(self):
        self.source.write_bytes(ROW * 30)
        with ThreadPoolExecutor(max_workers=4) as pool:
            outputs = list(pool.map(lambda _: query.collect_query(self.home), range(8)))
        self.assertTrue(all(r['events'] == outputs[0]['events'] for r in outputs))
        self.assertEqual(self.check_truth()['projectionCache']['sourcesRebuilt'], 0)


if __name__ == '__main__':
    unittest.main()
