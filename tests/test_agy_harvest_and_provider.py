"""Tests for AGY transcript parser, harvester, SQLite FK-safe upgrade, and runtime_provider."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
AGY_TRANSCRIPT = load_module(ROOT / "tools" / "kb-index" / "agy_transcript.py", name="sulde_test_agy_transcript")
SCHEMA_UPGRADE = load_module(ROOT / "tools" / "kb-index" / "memory_schema_upgrade.py", name="sulde_test_mem_upgrade")
AGY_HARVEST = load_module(ROOT / "scripts" / "kb" / "agy-harvest.py", name="sulde_test_agy_harvest")
RUNTIME_PROVIDER = load_module(ROOT / "scripts" / "kb" / "runtime_provider.py", name="sulde_test_runtime_provider")
LLM_RUNTIME = load_module(ROOT / "scripts" / "kb" / "llm-runtime.py", name="sulde_test_llm_runtime")


class AgyHarvestAndProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-agy-harvest-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.kb_home = self.root / "kb"
        self.kb_home.mkdir()

    def test_agy_transcript_parses_whitelist_and_resolves_truncated_fields(self) -> None:
        conv = self.root / "brain" / "conv-1234" / ".system_generated" / "logs"
        conv.mkdir(parents=True)
        compact = conv / "transcript.jsonl"
        full = conv / "transcript_full.jsonl"
        r1 = {
            "step_index": 1,
            "type": "USER_INPUT",
            "source": "USER_EXPLICIT",
            "content": "<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA><USER_REQUEST>Inspect SQLite schema</USER_REQUEST>",
            "timestamp": "2026-11-27T10:00:00Z",
        }
        r2_compact = {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "content": "truncated...",
            "truncated_fields": ["content"],
            "timestamp": "2026-11-27T10:00:05Z",
        }
        r2_full = {
            **r2_compact,
            "content": "Resolved full SQLite migration design.",
            "truncated_fields": [],
        }
        r3_drop = {"step_index": 3, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "ignore me"}
        compact.write_text(
            "\n".join(json.dumps(r) for r in (r1, r2_compact, r3_drop)) + "\n", encoding="utf-8"
        )
        full.write_text(
            "\n".join(json.dumps(r) for r in (r1, r2_full, r3_drop)) + "\n", encoding="utf-8"
        )

        p1 = AGY_TRANSCRIPT.parse_agy_record(r1, transcript_path=compact, line_number=1)
        p2 = AGY_TRANSCRIPT.parse_agy_record(r2_compact, transcript_path=compact, line_number=2)
        p3 = AGY_TRANSCRIPT.parse_agy_record(r3_drop, transcript_path=compact, line_number=3)
        self.assertIsNotNone(p1)
        self.assertEqual(p1["role"], "user")
        self.assertEqual(p1["text"], "Inspect SQLite schema")
        self.assertIsNotNone(p2)
        self.assertEqual(p2["role"], "assistant")
        self.assertEqual(p2["text"], "Resolved full SQLite migration design.")
        self.assertIsNone(p3)

    def test_sqlite_fk_safe_upgrade_enables_source_host_agy_and_preserves_rows(self) -> None:
        db_path = self.kb_home / "memory.db"
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(
                """
                CREATE TABLE mem_entries(
                    id INTEGER PRIMARY KEY,
                    project TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    source_host TEXT NOT NULL DEFAULT 'unknown'
                        CHECK(source_host IN ('claude', 'codex', 'import', 'unknown')),
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    embedded INTEGER DEFAULT 0,
                    UNIQUE(session_id, content_hash)
                );
                CREATE TABLE mem_vectors(
                    entry_id INTEGER PRIMARY KEY REFERENCES mem_entries(id) ON DELETE CASCADE,
                    vector BLOB NOT NULL
                );
                INSERT INTO mem_entries (id, project, session_id, source_host, role, content, content_hash, ts, embedded)
                VALUES (7, 'proj', 'sess-1', 'claude', 'assistant', 'Keep FK row', 'hash1', '2026-11-27T10:00:00Z', 0);
                INSERT INTO mem_vectors (entry_id, vector) VALUES (7, X'0001');
                """
            )
            conn.commit()
            self.assertTrue(SCHEMA_UPGRADE.ensure_agy_source_host(conn))
            # Idempotent on second call
            self.assertFalse(SCHEMA_UPGRADE.ensure_agy_source_host(conn))
            # Existing rows & FK intact
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("SELECT id, source_host FROM mem_entries").fetchall(), [(7, "claude")])
            self.assertEqual(conn.execute("SELECT entry_id FROM mem_vectors").fetchall(), [(7,)])
            # Now source_host='agy' succeeds
            conn.execute(
                "INSERT INTO mem_entries (project, session_id, source_host, role, content, content_hash, ts, embedded) "
                "VALUES ('proj', 'agy:conv-1', 'agy', 'assistant', 'AGY Row', 'hash2', '2026-11-27T10:01:00Z', 0)"
            )
            conn.commit()
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM mem_entries WHERE source_host='agy'").fetchone()[0],
                1,
            )
        finally:
            conn.close()

    def test_agy_harvest_ingests_memories_idempotently(self) -> None:
        brain_root = self.root / "brain"
        logs_dir = brain_root / "conv-harvest-1" / ".system_generated" / "logs"
        logs_dir.mkdir(parents=True)
        rows = [
            {
                "step_index": 1,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "content": "<USER_REQUEST>Decided to upgrade SQLite CHECK constraint to allow source_host agy cleanly.</USER_REQUEST>",
                "timestamp": "2026-11-27T10:00:00Z",
            },
            {
                "step_index": 2,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "content": "Completed atomic foreign-key-safe SQLite table rebuild for source_host='agy' in tools/kb-index/memory_schema_upgrade.py with verified index restoration.",
                "timestamp": "2026-11-27T10:00:05Z",
            },
        ]
        (logs_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        db_path = self.kb_home / "memory.db"
        state_path = self.kb_home / "agy-harvest-state.json"

        report1 = AGY_HARVEST.harvest(
            roots=[brain_root], days=0, db_path=db_path, state_path=state_path, kb_dir=self.kb_home
        )
        self.assertGreaterEqual(report1["entries_inserted"], 1)
        self.assertEqual(report1["source_host"], "agy")

        # Second pass with unchanged transcript is skipped via line watermark
        report2 = AGY_HARVEST.harvest(
            roots=[brain_root], days=0, db_path=db_path, state_path=state_path, kb_dir=self.kb_home
        )
        self.assertEqual(report2["entries_inserted"], 0)

        conn = sqlite3.connect(str(db_path))
        try:
            hosts = conn.execute("SELECT source_host FROM mem_entries").fetchall()
        finally:
            conn.close()
        self.assertTrue(hosts and all(h[0] == "agy" for h in hosts))

    def test_runtime_provider_agy_detection_cognitive_command_and_l3_contract(self) -> None:
        self.assertEqual(RUNTIME_PROVIDER.PROVIDERS, ("claude", "codex", "agy"))

        # Generic PLUGIN_ROOT alone MUST NOT trigger AGY detection
        self.assertEqual(RUNTIME_PROVIDER._host_evidence({"PLUGIN_ROOT": "/tmp/plugin"}), set())

        # Exclusive AGY marker selects 'agy'
        prov, exe = RUNTIME_PROVIDER.select_provider(
            environment={"ANTIGRAVITY_CONVERSATION_ID": "abc-123"},
            which=lambda name: f"/bin/{name}" if name == "agy" else None,
        )
        self.assertEqual((prov, exe), ("agy", "/bin/agy"))

        # Claude + Codex installed without host markers preserves exact historical error wording
        with self.assertRaisesRegex(RUNTIME_PROVIDER.ProviderError, "both Claude Code and Codex CLI"):
            RUNTIME_PROVIDER.select_provider(
                environment={},
                which=lambda name: f"/bin/{name}" if name in {"claude", "codex"} else None,
            )

        # Managed L3 task_command('agy') enforces sandbox, stream-json, session-only deny settings, no bypass
        self.assertEqual(RUNTIME_PROVIDER.task_transport("agy"), "stream-json")
        l3_cmd = RUNTIME_PROVIDER.task_command(
            "agy", "/usr/bin/agy", effort="medium", worktree=self.root, report=self.root / "report.md"
        )
        for flag in (
            "--input-format",
            "stream-json",
            "--output-format",
            "--mode",
            "accept-edits",
            "--sandbox",
            "--disable-slash-commands",
            "--effort",
            "medium",
            "--settings",
            "--print=",
        ):
            self.assertIn(flag, l3_cmd)
        self.assertNotIn("--dangerously-skip-permissions", l3_cmd)
        settings = json.loads(l3_cmd[l3_cmd.index("--settings") + 1])
        self.assertIs(settings["enableTerminalSandbox"], True)
        self.assertIn("command(git push*)", settings["permissions"]["deny"])
        self.assertIn("command(git commit*)", settings["permissions"]["deny"])
        self.assertIn("read_url(*)", settings["permissions"]["deny"])
        with self.assertRaises(RUNTIME_PROVIDER.ProviderError):
            RUNTIME_PROVIDER.task_command(
                "agy", "/usr/bin/agy", effort="medium", worktree=self.root, report=self.root.parent / "escape.md"
            )

        # Cognitive command uses verified stream-json flags
        self.assertEqual(RUNTIME_PROVIDER.cognitive_transport("agy"), "stream-json")
        cmd = RUNTIME_PROVIDER.cognitive_command("agy", "/usr/bin/agy")
        for flag in ("--input-format", "stream-json", "--mode", "plan", "--sandbox", "--disable-slash-commands", "--print="):
            self.assertIn(flag, cmd)

        # Model dispatch plan for agy never emits Claude or Codex slash commands
        plan = RUNTIME_PROVIDER.model_dispatch_plan(provider="agy", capability_tier="balanced")
        rendered = "\n".join(
            RUNTIME_PROVIDER.render_dispatch_instructions(plan, task_path=".ai-workspace/tasks/demo.md")
        )
        self.assertEqual(plan["provider"], "agy")
        self.assertNotIn("/assign", rendered)
        self.assertNotIn("/reasoning", rendered)

        # NDJSON cognitive transport parser extracts native AGY 1.5.x event-keyed & legacy result text cleanly
        ok_native, text_native, err_native = LLM_RUNTIME._extract_stream_json_text(
            '{"event":"init","conversation_id":"c1","init":{"cwd":"/tmp"}}\n'
            '{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"agent_response","text_delta":"hello "}}\n'
            '{"event":"step_update","step_update":{"step_index":2,"state":"DONE","step_type":"agent_response","text_delta":"agy"}}\n'
            '{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":"hello agy\\n"}}\n'
        )
        self.assertTrue(ok_native, err_native)
        self.assertEqual(text_native, "hello agy\n")
        ok_delta, text_delta, err_delta = LLM_RUNTIME._extract_stream_json_text(
            '{"event":"step_update","step_update":{"step_index":1,"state":"DONE","step_type":"agent_response","text_delta":"from delta"}}\n'
            '{"event":"result","result":{"conversation_id":"c1","status":"SUCCESS","response":""}}\n'
        )
        self.assertTrue(ok_delta, err_delta)
        self.assertEqual(text_delta, "from delta")
        ok_err, _text_err, err_reason = LLM_RUNTIME._extract_stream_json_text(
            '{"event":"result","result":{"status":"ERROR","response":"","error":"boom","finished_reason":"error"}}\n'
        )
        self.assertFalse(ok_err)
        self.assertIn("boom", err_reason)
        ok, text, err = LLM_RUNTIME._extract_stream_json_text(
            '{"type":"assistant","message":{"content":[{"type":"text","text":"hello agy"}]}}\n'
            '{"type":"result","result":"hello agy"}\n'
        )
        self.assertTrue(ok, err)
        self.assertEqual(text, "hello agy")


if __name__ == "__main__":
    unittest.main()
