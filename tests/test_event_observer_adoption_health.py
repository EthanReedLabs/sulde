"""Producer-adapter alignment tests for mem-adoption-health.jsonl."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from sulde.loader import load_module


ROOT = Path(__file__).resolve().parents[1]
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_test_mah_observer")
MEM_CAPTURE = load_module(ROOT / "hooks" / "lib" / "mem_capture.py", name="sulde_test_mah_mem_capture")

NOW = "2026-11-29T01:00:00Z"


class MemoryAdoptionHealthContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="sulde-mah-health-")
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name) / "kb"
        self.home.mkdir()
        self.source = EVENT_OBSERVER.EventSource(
            root=self.home,
            path=self.home / "mem-adoption-health.jsonl",
            logical_name="kb:mem-adoption-health.jsonl",
            kind="memory-adoption-health",
            adapter=EVENT_OBSERVER.adapt_memory_adoption_health,
        )

    def test_all_mem_capture_health_statuses_are_accepted_without_violations(self) -> None:
        emitted_rows = [
            {"opportunity_id": "opp-1", "status": "classified", "session_id": "sess-1", "event_count": 2},
            {"status": "skipped", "skip_reason": "no_transcript", "session_id": "sess-1"},
            {"status": "skipped", "skip_reason": "no_latest_recall", "session_id": "sess-1"},
            {"opportunity_id": "opp-2", "status": "skipped", "skip_reason": "empty_or_invalid_injected", "session_id": "sess-1"},
            {"opportunity_id": "opp-3", "status": "skipped", "skip_reason": "invalid_injected_ids", "session_id": "sess-1"},
            {"opportunity_id": "opp-4", "status": "write_failed", "error": "PermissionError", "session_id": "sess-1"},
            {"status": "source_unavailable", "error": "FileNotFoundError", "session_id": "sess-1"},
            {"status": "source_parse_error", "session_id": "sess-1", "complete_line_errors": 3},
            {"status": "capture_failed", "error": "RuntimeError"},
        ]
        for row in emitted_rows:
            MEM_CAPTURE._append_health_event(self.home, row)

        snapshot = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        summary = snapshot["summary"]
        self.assertTrue(summary["contract_healthy"])
        self.assertEqual(summary["contract_violations"], 0)
        self.assertEqual(summary["unsupported_rows"], 0)
        self.assertEqual(summary["invalid_rows"], 0)
        self.assertEqual(summary["events_total"], len(emitted_rows))

        by_outcome = {event["outcome"]: event for event in snapshot["events"]}
        self.assertEqual(by_outcome["source_unavailable"]["attributes"]["error_kind"], "FileNotFoundError")
        self.assertIsNone(by_outcome["source_unavailable"]["attributes"]["complete_line_errors"])
        self.assertEqual(by_outcome["source_parse_error"]["attributes"]["complete_line_errors"], 3)
        self.assertEqual(by_outcome["capture_failed"]["attributes"]["error_kind"], "RuntimeError")
        skip_reasons = {
            event["attributes"]["skip_reason"]
            for event in snapshot["events"]
            if event["outcome"] == "skipped"
        }
        self.assertEqual(
            skip_reasons,
            {"no_transcript", "no_latest_recall", "empty_or_invalid_injected", "invalid_injected_ids"},
        )
        self.assertNotIn("sess-1", json.dumps(snapshot, ensure_ascii=False))

        status = EVENT_OBSERVER.status_projection(self.home, persist_cache=False)
        self.assertTrue(status["event_contract_healthy"])
        self.assertEqual(status["event_contract_violations"], 0)
        self.assertEqual(status["event_unsupported_rows"], 0)
        self.assertEqual(status["event_observations_total"], len(emitted_rows))

    def test_unknown_status_skip_reason_or_invalid_fields_are_still_rejected(self) -> None:
        unsupported_rows = [
            {"ts": NOW, "status": "bogus_status", "session_id": "sess-1"},
            {"ts": NOW, "status": "skipped", "skip_reason": "bogus_reason", "session_id": "sess-1"},
        ]
        for row in unsupported_rows:
            with self.subTest(row=row), self.assertRaises(EVENT_OBSERVER.UnsupportedRow):
                EVENT_OBSERVER.adapt_memory_adoption_health(row, self.source, 1)

        invalid_rows = [
            {"ts": NOW, "status": "source_unavailable", "error": "not an exception type!"},
            {"ts": NOW, "status": "classified", "event_count": -1},
            {"ts": NOW, "status": "classified", "event_count": True},
            {"ts": NOW, "status": "source_parse_error", "complete_line_errors": -1},
            {"ts": NOW, "status": "source_parse_error", "complete_line_errors": True},
            {"ts": NOW, "status": "source_parse_error", "complete_line_errors": "3"},
        ]
        for row in invalid_rows:
            with self.subTest(row=row), self.assertRaises(EVENT_OBSERVER.EventContractError):
                EVENT_OBSERVER.adapt_memory_adoption_health(row, self.source, 1)

        health_file = self.home / "mem-adoption-health.jsonl"
        health_file.write_text(
            "".join(json.dumps(r) + "\n" for r in (*unsupported_rows, *invalid_rows[:2])),
            encoding="utf-8",
        )
        snapshot = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertFalse(snapshot["summary"]["contract_healthy"])
        self.assertEqual(snapshot["summary"]["unsupported_rows"], 2)
        self.assertEqual(snapshot["summary"]["invalid_rows"], 2)
        self.assertEqual(snapshot["summary"]["contract_violations"], 4)


if __name__ == "__main__":
    unittest.main()
