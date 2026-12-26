"""Source identity and capture/recovery through the real producer functions."""
from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/kb-index"))
import memory

SOURCE = runpy.run_path(str(ROOT / "hooks/lib/memory_source.py"))
CAPTURE = runpy.run_path(str(ROOT / "hooks/lib/mem_capture.py"))
HARVEST = runpy.run_path(str(ROOT / "scripts/kb/codex-harvest.py"))
RECALL = runpy.run_path(str(ROOT / "hooks/lib/mem_recall.py"))


class SourceMetadataTests(unittest.TestCase):
    def test_full_redacted_identity_survives_a_bounded_prefix(self):
        text = "a" * 4000 + "later verification failed"
        source = SOURCE["message_source"](text, "assistant", 4000,
            path=Path("/private/fixture/transcript.jsonl"), line=4)
        self.assertEqual(source["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertEqual(source["original_chars"], 4025)
        self.assertEqual(source["stored_chars"], 4000)
        self.assertTrue(source["truncated"])
        self.assertEqual(json.loads(source["ref"])["line"], 4)
        self.assertEqual(source["type"], "assistant_statement")

    def test_prompt_without_durable_source_does_not_invent_one(self):
        source = SOURCE["message_source"]("a visible user request", "user", 4000)
        self.assertEqual(source["ref"], "")
        self.assertEqual(source["type"], "user_statement")
        self.assertNotIn("verified", source)

    def test_only_visible_text_blocks_are_extracted(self):
        blocks = [{"type": "text", "text": "public reply"},
            {"type": "thinking", "text": "private reasoning"},
            {"type": "tool_result", "text": "raw tool output"}]
        self.assertEqual(SOURCE["text_content"](blocks), "public reply")
        self.assertFalse(SOURCE["visible_message"]({"channel": "analysis"}))
        self.assertFalse(SOURCE["visible_message"]({}, {"channel": "reasoning"}))
        self.assertTrue(SOURCE["visible_message"]({"channel": "final"}))

    def test_legacy_prefix_before_strip_length_is_preserved(self):
        text = "a" * 3990 + " " * 10 + "final result"
        source = SOURCE["message_source"](text, "assistant", 4000,
            stored_text=text[:4000])
        self.assertEqual(source["stored_chars"], 3990)
        self.assertTrue(source["truncated"])


class CaptureEntryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.database = memory.initialize(self.home / "memory.db")
        self.transcript = self.home / "transcript.jsonl"

    @staticmethod
    def assistant(text, **extra):
        return {"uuid": "event-" + str(len(text)), "timestamp": "2026-11-15T00:00:00Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}, **extra}

    def payload(self, prompt="继续"):
        return {"prompt": prompt, "client": "claude", "session_id": "capture-fixture",
            "cwd": str(self.home / "project"), "transcript_path": str(self.transcript)}

    def rows(self):
        with sqlite3.connect(self.database) as db:
            return db.execute("SELECT role, content FROM mem_entries ORDER BY id").fetchall()

    def offset(self):
        db = memory.connect(self.database)
        try:
            return memory.capture_offset(db, str(self.transcript))
        finally:
            db.close()

    def test_every_public_assistant_event_is_captured_not_only_the_last(self):
        first = self.assistant("The first result still has an unresolved failure.")
        second = self.assistant("The final report confirms the scoped repair only.")
        private = self.assistant("Never save this private analysis text.", channel="analysis")
        self.transcript.write_text("".join(json.dumps(x) + "\n" for x in [first, private, second]))
        calls = []
        original = memory.add_entry
        def observe(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)
        with mock.patch.object(memory, "add_entry", side_effect=observe):
            self.assertEqual(CAPTURE["run"](self.payload()), 2)
        self.assertEqual([r[1] for r in self.rows()], [first["message"]["content"][0]["text"], second["message"]["content"][0]["text"]])
        self.assertEqual(self.offset(), self.transcript.stat().st_size)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c["source"]["ref"] for c in calls))
        self.assertEqual(CAPTURE["run"](self.payload()), 0)

    def test_partial_final_line_is_not_consumed_and_recovers_after_append(self):
        first = json.dumps(self.assistant("A complete first observation with useful context.")) + "\n"
        second = json.dumps(self.assistant("A second observation whose JSON is still being written."))
        cut = len(second) // 2
        self.transcript.write_text(first + second[:cut])
        self.assertEqual(CAPTURE["run"](self.payload()), 1)
        self.assertEqual(self.offset(), len(first.encode()))
        with self.transcript.open("a") as stream:
            stream.write(second[cut:] + "\n")
        self.assertEqual(CAPTURE["run"](self.payload()), 1)
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.offset(), self.transcript.stat().st_size)

    def test_storage_failure_rolls_back_entries_and_offset_then_recovers(self):
        records = [self.assistant("First captured result must rollback on later failure."),
            self.assistant("Second captured result injected storage failure here.")]
        self.transcript.write_text("".join(json.dumps(x) + "\n" for x in records))
        original = memory.add_entry
        count = 0
        def fail_second(*args, **kwargs):
            nonlocal count
            count += 1
            if count == 2:
                raise sqlite3.OperationalError("fixture write failure")
            return original(*args, **kwargs)
        with mock.patch.object(memory, "add_entry", side_effect=fail_second):
            self.assertEqual(CAPTURE["run"](self.payload()), 0)
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.offset(), 0)
        self.assertEqual(CAPTURE["run"](self.payload()), 2)
        self.assertEqual(len(self.rows()), 2)

    def test_source_digest_is_after_secret_redaction(self):
        secret = "sk-" + "a" * 30
        self.transcript.write_text(json.dumps(self.assistant("Observed token " + secret + " in a diagnostic reply.")) + "\n")
        calls = []
        original = memory.add_entry
        def observe(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)
        with mock.patch.object(memory, "add_entry", side_effect=observe):
            self.assertEqual(CAPTURE["run"](self.payload()), 1)
        captured = calls[0]
        self.assertNotIn(secret, captured["content"])
        self.assertEqual(captured["source"]["sha256"], hashlib.sha256(captured["content"].encode()).hexdigest())
        self.assertNotIn(secret, json.dumps(captured["source"]))

    def test_durable_source_keeps_full_digest_and_precise_truncation(self):
        text = "x" * 4000 + "The final verification failed outside the stored prefix."
        self.transcript.write_text(json.dumps(self.assistant(text)) + "\n")
        self.assertEqual(CAPTURE["run"](self.payload()), 1)
        db = memory.connect(self.database)
        try:
            row = db.execute("SELECT id,content,content_hash FROM mem_entries").fetchone()
            source = memory.entry_source(db, row["id"])
        finally:
            db.close()
        self.assertEqual(len(row["content"]), 4000)
        self.assertEqual(source["sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertNotEqual(source["sha256"], row["content_hash"])
        self.assertEqual(source["stored_chars"], 4000)
        self.assertEqual(source["original_chars"], len(text))
        self.assertTrue(source["truncated"])
        ref = json.loads(source["ref"])
        self.assertEqual((ref["offset"], ref["end_offset"]), (0, self.transcript.stat().st_size))

    def test_corrupt_complete_line_is_reported_without_source_text(self):
        damaged = "private malformed source token must not enter diagnostics"
        self.transcript.write_text(damaged + "\n" + json.dumps(
            self.assistant("A valid public observation after a damaged complete line.")) + "\n")
        self.assertEqual(CAPTURE["run"](self.payload()), 1)
        self.assertEqual(self.offset(), self.transcript.stat().st_size)
        diagnostics = (self.home / "mem-adoption-health.jsonl").read_text()
        rows = [json.loads(line) for line in diagnostics.splitlines()]
        self.assertTrue(any(row.get("status") == "source_parse_error" and row.get("complete_line_errors") == 1 for row in rows))
        self.assertNotIn(damaged, diagnostics)
        self.assertEqual(CAPTURE["run"](self.payload()), 0)


class HarvestBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.source = self.home / "rollout-fixture.jsonl"

    @staticmethod
    def event(text, channel="final"):
        return {"type": "response_item", "timestamp": "2026-11-15T00:00:00Z", "payload": {
            "type": "message", "role": "assistant", "channel": channel,
            "content": [{"type": "output_text", "text": text}]}}

    def write(self, records):
        self.source.write_text("".join(json.dumps(r) + "\n" for r in records))

    def run_harvest(self, dry_run=False):
        with mock.patch.dict(HARVEST["run"].__globals__, {"rollout_files": lambda *_: [self.source]}):
            return HARVEST["run"](7, dry_run)

    def test_analysis_hidden_blocks_and_partial_tail_are_not_collected(self):
        public = self.event("The visible final response is a historical statement.")
        private = self.event("Private reasoning must never be harvested.", "analysis")
        self.write([private, public])
        with self.source.open("a") as stream:
            stream.write(json.dumps(self.event("An unfinished but parseable JSONL event.")))
        entries, count, errors = HARVEST["parse_file"](self.source, 0)
        self.assertEqual((len(entries), count, errors), (1, 2, 0))
        self.assertEqual(entries[0]["content"], public["payload"]["content"][0]["text"])
        self.assertEqual(json.loads(entries[0]["source"]["ref"])["line"], 2)

    def test_legacy_json_cursor_rescan_does_not_duplicate_prefix_key(self):
        text = "a" * 3990 + " " * 10 + "last result"
        self.write([self.event(text)])
        database = memory.initialize(self.home / "memory.db")
        db = memory.connect(database)
        try:
            memory.add_entry(db, project="unknown", session_id="codex:fixture", source_host="codex",
                role="assistant", content=text[:4000], ts="2026-11-15T00:00:00Z")
            db.commit()
        finally:
            db.close()
        (self.home / "codex-harvest-state.json").write_text(json.dumps({str(self.source): 1}))
        result = self.run_harvest()
        self.assertEqual(result["new_entries"], 0)
        db = memory.connect(database)
        try:
            self.assertEqual(db.execute("SELECT count(*) FROM mem_entries").fetchone()[0], 1)
            self.assertEqual(memory.capture_offset(db, "codex-lines:" + str(self.source)), 1)
        finally:
            db.close()

    def test_db_cursor_failure_does_not_commit_or_advance_projection(self):
        self.write([self.event("A harvest entry needs atomic acceptance with its offset.")])
        database = memory.initialize(self.home / "memory.db")
        with mock.patch.object(memory, "set_capture_offset", side_effect=sqlite3.OperationalError("fixture offset failure")):
            result = self.run_harvest()
        self.assertEqual(result["failed_files"], 1)
        db = memory.connect(database)
        try:
            self.assertEqual(db.execute("SELECT count(*) FROM mem_entries").fetchone()[0], 0)
            self.assertEqual(memory.capture_offset(db, "codex-lines:" + str(self.source)), 0)
        finally:
            db.close()
        state = json.loads((self.home / "codex-harvest-state.json").read_text())
        self.assertNotIn(str(self.source), state)
        self.assertEqual(self.run_harvest()["new_entries"], 1)
        self.assertEqual(self.run_harvest()["new_entries"], 0)

    def test_postgres_dry_run_only_parses_without_connect_or_local_db(self):
        self.write([self.event("A visible response for parse-only PostgreSQL preflight.")])
        config = self.home / "storage.json"
        config.write_text(json.dumps({"schema": "sulde-storage-v1", "backend": "postgres",
            "store_id": "fixture-pg", "dsn_env": "TEST_CAPTURE_PG_DSN"}))
        with mock.patch.dict(os.environ, {"TEST_CAPTURE_PG_DSN": "host=invalid dbname=fixture"}), \
                mock.patch.object(memory, "connect", side_effect=AssertionError("dry run connected")):
            result = self.run_harvest(True)
        self.assertEqual(result["parsed_entries"], 1)
        self.assertEqual(result["new_entries"], 0)
        self.assertEqual(result["dry_run_mode"], "parse_only")
        self.assertFalse((self.home / "memory.db").exists())
        self.assertFalse((self.home / "codex-harvest-state.json").exists())

    def test_corrupt_middle_line_is_counted_and_partial_tail_stays_unconsumed(self):
        self.source.write_text("{broken complete row}\n" + json.dumps(self.event(
            "A public observation after the corrupt source row.")) + "\n" + "{unfinished")
        result = self.run_harvest()
        self.assertEqual((result["new_entries"], result["parse_errors"], result["failed_files"]), (1, 1, 0))
        db = memory.connect()
        try:
            self.assertEqual(memory.capture_offset(db, "codex-lines:" + str(self.source)), 2)
        finally:
            db.close()


class RecallScopeTests(unittest.TestCase):
    def test_automatic_recall_sends_scope_before_candidates_are_ranked(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / "memory.db").touch()
            (home / "recall-groups.json").write_text(json.dumps({"groups": [["fixture", "related"]]}))
            result = SimpleNamespace(ok=True, stdout="[]", stderr="", detail="", status="ok")
            g = RECALL["run"].__globals__
            with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home)}), \
                    mock.patch.dict(g, {"project_name": lambda _: "fixture"}), \
                    mock.patch.object(g["kb_cli"], "run_cli", return_value=result) as run:
                RECALL["run"]({"prompt": "Recall the original project constraint and its current evidence.", "cwd": str(home)})
            arguments = run.call_args.args[3]
            scopes = [arguments[i + 1] for i, arg in enumerate(arguments) if arg == "--scope-project"]
            self.assertEqual(scopes, ["fixture", "related"])
            self.assertEqual(arguments[arguments.index("--project") + 1], "fixture")

    def test_postgres_recall_does_not_require_memory_file(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            (home / "storage.json").write_text(json.dumps({"schema": "sulde-storage-v1", "backend": "postgres",
                "store_id": "fixture-pg", "dsn_env": "TEST_CAPTURE_PG_DSN"}))
            result = SimpleNamespace(ok=True, stdout="[]", stderr="", detail="", status="ok")
            g = RECALL["run"].__globals__
            with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home), "TEST_CAPTURE_PG_DSN": "host=invalid dbname=fixture"}), \
                    mock.patch.object(g["kb_cli"], "run_cli", return_value=result) as run:
                RECALL["run"]({"prompt": "Recall a relevant source from the configured storage.", "cwd": str(home)})
            run.assert_called_once()
            self.assertFalse((home / "memory.db").exists())


if __name__ == "__main__":
    unittest.main()
