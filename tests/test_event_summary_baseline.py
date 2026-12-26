"""Same public status API and assertions on old and candidate implementations."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_SUMMARY_TEST_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "scripts/kb"))
import event_observer as observer

ROW = b'{"ts":"2026-10-21T00:00:00Z","message":"private-fixture"}\n'


class SummaryBaselineTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.source = self.home / "notify-log.jsonl"

    @contextmanager
    def adapters(self):
        adapter = mock.Mock(wraps=observer.adapt_notification)
        sources = tuple((path, kind, adapter if path == "notify-log.jsonl" else fn)
                        for path, kind, fn in observer._HOME_EXACT_SOURCES)
        with mock.patch.object(observer, "_HOME_EXACT_SOURCES", sources):
            yield adapter

    def query(self, rows, *, persist=True):
        result = observer.status_projection(self.home, persist_cache=persist)
        self.assertEqual(result["event_rows_total"], rows)
        return result

    def test_small_normal_control(self):
        self.source.write_bytes(ROW)
        with self.adapters() as adapter:
            self.assertTrue(self.query(1)["event_contract_healthy"])
            adapter.reset_mock()
            self.assertTrue(self.query(1, persist=False)["event_contract_healthy"])
            adapter.assert_not_called()
            with self.source.open("ab") as stream:
                stream.write(ROW)
            self.query(2)
            self.assertEqual([call.args[2] for call in adapter.call_args_list], [2])

    def test_growth_beyond_full_event_cache_cap_keeps_summary_warm(self):
        # External capacity boundary only; unchanged adapter/collector/writer.
        globals_ = observer._projection_cache.write_cache.__globals__
        with mock.patch.dict(globals_, {"MAX_CACHE_BYTES": 8192}), self.adapters() as adapter:
            self.source.write_bytes(ROW)
            self.query(1)
            with self.source.open("ab") as stream:
                stream.write(ROW * 127)
            self.query(128)
            adapter.reset_mock()
            self.query(128, persist=False)
            adapter.assert_not_called()

    def test_bad_complete_row_does_not_force_historical_replay(self):
        self.source.write_bytes(ROW * 40 + b'{bad row}\n' + ROW)
        with self.adapters() as adapter:
            first = self.query(42)
            self.assertEqual(first["event_invalid_rows"], 1)
            self.assertFalse(first["event_contract_healthy"])
            adapter.reset_mock()
            second = self.query(42, persist=False)
            self.assertEqual(second["event_invalid_rows"], 1)
            self.assertFalse(second["event_contract_healthy"])
            adapter.assert_not_called()


if __name__ == "__main__":
    unittest.main()
