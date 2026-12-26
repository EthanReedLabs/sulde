"""S1 (V1+V2) tests for Sulde v0.13.2-dev AC-1: memory ingest hygiene, legacy shield, and active-window dedup."""

from __future__ import annotations

from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]

HYGIENE = load_module(ROOT / "tools" / "kb-index" / "memory_ingest_hygiene.py", name="sulde_v0132_ingest_hygiene")
MEMORY = load_module(ROOT / "tools" / "kb-index" / "memory.py", name="sulde_v0132_memory")
MEM_CAPTURE = load_module(ROOT / "hooks" / "lib" / "mem_capture.py", name="sulde_v0132_mem_capture")
MEM_FILTER = load_module(ROOT / "hooks" / "lib" / "mem_recall_filter.py", name="sulde_v0132_mem_filter")
MEM_RECALL = load_module(ROOT / "hooks" / "lib" / "mem_recall.py", name="sulde_v0132_mem_recall")
MEM_IPC = load_module(ROOT / "hooks" / "lib" / "mem_recall_ipc.py", name="sulde_v0132_mem_ipc")
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
AGY_HARVEST = load_module(ROOT / "scripts" / "kb" / "agy-harvest.py", name="sulde_v0132_agy_harvest")
CODEX_HARVEST = load_module(ROOT / "scripts" / "kb" / "codex-harvest.py", name="sulde_v0132_codex_harvest")

SAMPLE_ID_36109 = (
    "[Your MEMORY.md was updated]\n"
    "Added: <<< - 2026-12-03: Sulde v0.13.2 dev baseline snapshot recorded for item #59 >>>"
)
SAMPLE_ID_36109_MULTILINE = (
    "[Your MEMORY.md changed]\nRemoved: <<<\n- 2026-12-02: old item\n>>>\n"
    "Added: <<<\n- 2026-12-03: Sulde v0.13.2 dev baseline snapshot recorded\n>>>"
)
SAMPLE_ID_35945 = "正在核对 Sulde 演进待办清单，准备进入下一阶段。"
SAMPLE_PREMORTEM1_FENCE = (
    "请分析下面日志块为什么会被错误剥离：\n"
    "```markdown\n[Your MEMORY.md was updated]\nAdded: <<<\n"
    "- 2026-12-03: quoted diff example inside fenced block\n>>>\n"
    "[Orca: active chats]\n```\n这段 fenced code block 必须逐字节保留。"
)
SAMPLE_PREMORTEM1_PROSE = (
    "排查日志里出现 Added: <<< - 2026-12-03 >>> 和 [Orca: active chats] 文本引用的场景，确认不会误删正文。"
)


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def _codex_msg(text: str, *, role: str = "assistant", ts: str = "2026-12-03T07:00:00Z") -> str:
    return json.dumps(
        {
            "timestamp": ts, "type": "response_item",
            "payload": {
                "type": "message", "role": role, "phase": "final_answer",
                "content": [{"type": "output_text" if role == "assistant" else "input_text", "text": text}],
            },
        },
        ensure_ascii=False,
    )


def _seed_raw_rows(db_path: Path, rows: list[dict[str, str]]) -> None:
    """Seed memory.db directly to simulate pre-existing legacy rows."""
    with closing(MEMORY.connect(db_path)) as conn:
        for row in rows:
            MEMORY.add_entry(
                conn,
                project=row.get("project", "demo"),
                session_id=row.get("session_id", "agy:hist-1"),
                source_host=row.get("source_host", "agy"),
                role=row.get("role", "assistant"),
                content=row["content"],
                ts=row.get("ts", "2026-12-01T06:00:00Z"),
            )
        conn.commit()


class TestMemoryIngestHygieneUnit(unittest.TestCase):
    def test_strip_envelopes_and_sanitize_polluted_samples(self) -> None:
        r_empty = HYGIENE.sanitize_for_ingest("   \n\t ", "user")
        self.assertEqual((r_empty["keep"], r_empty["skip_reason"]), (False, "empty"))

        for sample in (
            SAMPLE_ID_36109,
            SAMPLE_ID_36109_MULTILINE,
            "Added: <<< - 2026-12-03: standalone single-line orca diff >>>",
            "[Orca: your items in Needs you: #59]",
            "[ORCA:SYNC ok]",
            "[Your SOUL.md was updated]\n<<<\nSOUL policy\n>>>",
            "Updated: <<< - 2026-12-03: updated block >>>",
            "Changed: <<<\n- 2026-12-03: changed block\n>>>",
        ):
            with self.subTest(sample=sample[:48]):
                res = HYGIENE.sanitize_for_ingest(sample, "user")
                self.assertEqual((res["keep"], res["content"], res["skip_reason"], res["cleaned_chars"]), (False, "", "empty_after_envelope_strip", 0))
                self.assertTrue(res["stripped_envelopes"])

        self.assertEqual(HYGIENE.sanitize_for_ingest("NO_REPLY", "assistant")["skip_reason"], "no_reply")
        r_env_nr = HYGIENE.sanitize_for_ingest("[Orca: active chats]\n\nNO_REPLY", "assistant")
        self.assertEqual((r_env_nr["keep"], r_env_nr["skip_reason"]), (False, "no_reply"))
        self.assertTrue(r_env_nr["stripped_envelopes"])

        for status_sample in ("ORCA:ITEMS #59 in_progress", "TERM_STATUS=ready\nTERM_EXIT_CODE=0", "ORCA:ITEMS count=2\nTERM_DONE", "ORCA:SYNC ok"):
            with self.subTest(status=status_sample):
                res = HYGIENE.sanitize_for_ingest(status_sample, "assistant")
                self.assertEqual((res["keep"], res["skip_reason"]), (False, "machine_status_header"))

        trailing = "修复 Windows SQLite 并发读锁超时问题\n\n[Your MEMORY.md changed]\nAdded: <<<\n- 2026-12-03: note\n>>>"
        r_trail = HYGIENE.sanitize_for_ingest(trailing, "user")
        self.assertEqual((r_trail["keep"], r_trail["content"]), (True, "修复 Windows SQLite 并发读锁超时问题"))
        self.assertIn("orca_diff:added", r_trail["stripped_envelopes"])

    def test_transition_blurb_positive_match_and_zero_false_drops(self) -> None:
        for blurb in (
            SAMPLE_ID_35945,
            "正在检查当前任务清单，马上同步进展。",
            "好的，我现在先阅读一下相关说明。",
            "收到，接下来我会整理一下当前进度。",
            "Let me inspect the workspace status now.",
            "Running the checks right now.",
        ):
            with self.subTest(blurb=blurb):
                self.assertTrue(HYGIENE.is_transition_blurb(blurb, "assistant"))
                res = HYGIENE.sanitize_for_ingest(blurb, "assistant")
                self.assertEqual((res["keep"], res["skip_reason"]), (False, "transition_blurb"))

        self.assertFalse(HYGIENE.is_transition_blurb(SAMPLE_ID_35945, "user"))
        self.assertFalse(HYGIENE.is_transition_blurb(SAMPLE_ID_35945, "summary"))
        self.assertFalse(HYGIENE.is_transition_blurb(SAMPLE_ID_35945, None))
        self.assertTrue(HYGIENE.sanitize_for_ingest(SAMPLE_ID_35945, "user")["keep"])
        self.assertTrue(HYGIENE.sanitize_for_ingest(SAMPLE_ID_35945, "summary")["keep"])
        self.assertTrue(HYGIENE.sanitize_for_ingest("NO_REPLY", "summary")["keep"])
        self.assertFalse(HYGIENE.sanitize_for_ingest(SAMPLE_ID_36109, "summary")["keep"])

        kept_samples = (
            "First turn reply completed cleanly before second turn.",
            "First harvested observation with full context.",
            "Second incremental observation after byte seek.",
            "Bounded capture test message number 1 with durable content.",
            "答案是 **42**",
            "正在排查 hooks/lib/mem_capture.py 的写入边界。",
            "正在核对 SQLite 报错根因并准备修复。",
            "Let me check `mem_recall.py` for the root cause.",
            "Checking commit SHA deadbeef -> PASS rc=0.",
            "正在检查清单。\n补充结论：必须保留 summary 行。",
        )
        for sample in kept_samples:
            with self.subTest(kept=sample):
                self.assertFalse(HYGIENE.is_transition_blurb(sample, "assistant"))
                res = HYGIENE.sanitize_for_ingest(sample, "assistant")
                self.assertEqual((res["keep"], res["content"]), (True, sample))

    def test_premortem1_preserves_fenced_code_blocks_and_interior_quotes_byte_for_byte(self) -> None:
        unclosed_fence_end = "示例日志：\n```text\nAdded: <<<\n- 2026-12-03: inside unclosed fence\n>>>"
        leading_fence = "```text\n[Orca: active chats]\nAdded: <<< - 2026-12-03 >>>\n```\n请分析上面代码块的解析逻辑。"
        ending_fence = "复现用例：\n```text\nAdded: <<<\n- 2026-12-03: fenced at tail\n>>>\n```"
        for sample in (SAMPLE_PREMORTEM1_FENCE, SAMPLE_PREMORTEM1_PROSE, unclosed_fence_end, leading_fence, ending_fence):
            with self.subTest(sample=sample[:48]):
                cleaned, stripped = HYGIENE.strip_ingest_envelopes(sample)
                self.assertEqual((cleaned, stripped), (sample, []))
                res = HYGIENE.sanitize_for_ingest(sample, "user")
                self.assertEqual((res["keep"], res["content"]), (True, sample))
                self.assertFalse(HYGIENE.is_legacy_polluted_row(sample, "user"))

        combined = f"[Orca: active chats]\n\n{SAMPLE_PREMORTEM1_FENCE}"
        res_comb = HYGIENE.sanitize_for_ingest(combined, "user")
        self.assertEqual((res_comb["keep"], res_comb["content"], res_comb["stripped_envelopes"]), (True, SAMPLE_PREMORTEM1_FENCE, ["orca_header"]))

    def test_zero_runtime_io_fallback_import_and_linear_time_bound(self) -> None:
        started = time.perf_counter()
        big_unclosed = "Added: <<< " + ("x" * 40000)
        self.assertEqual(HYGIENE.strip_ingest_envelopes(big_unclosed), (big_unclosed, []))
        self.assertLess(time.perf_counter() - started, 0.5)

        mod_path = ROOT / "tools" / "kb-index" / "memory_ingest_hygiene.py"
        audit_code = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('mih', {str(mod_path)!r})\n"
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
            "def _audit(event, _args):\n"
            "    if event in {'open', 'os.scandir', 'subprocess.Popen', 'os.mkdir', 'os.remove', 'os.rename'}:\n"
            "        raise AssertionError('unexpected I/O: ' + event)\n"
            "sys.addaudithook(_audit)\n"
            "assert mod.sanitize_for_ingest('Added: <<< - 2026-12-03 >>>', 'user')['skip_reason'] == 'empty_after_envelope_strip'\n"
            "assert mod.is_transition_blurb('正在核对 Sulde 演进待办清单，准备进入下一阶段。', 'assistant') is True\n"
            "assert mod.is_legacy_polluted_row('ORCA:ITEMS #59', 'assistant') is True\n"
            "print('ZERO_IO_OK')\n"
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run([sys.executable, "-B", "-c", audit_code], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, check=False)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "ZERO_IO_OK")


class TestThreeProducersIngestHygieneAndAdoption(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0132-ingest-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.kb_home, self.workspace = self.root / "kb", self.root / "demo"
        self.kb_home.mkdir()
        self.workspace.mkdir()
        self.db_path = MEMORY.initialize(self.kb_home / "memory.db")

    def _stored_rows(self) -> list[tuple[str, str]]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return conn.execute("SELECT role, content FROM mem_entries ORDER BY id").fetchall()

    def test_mem_capture_blocks_pollution_preserves_fence_and_keeps_short_adoption_reply(self) -> None:
        recall_ts = datetime(2026, 12, 3, 7, 0, 0, tzinfo=timezone.utc)
        _seed_raw_rows(self.db_path, [{
            "project": "demo", "session_id": "agy:prev-adopt", "source_host": "agy",
            "role": "assistant", "content": "青铜门压缩验证的答案是 42，发布前必须核对。", "ts": "2026-12-02T07:00:00Z",
        }])
        with mock.patch.object(RECALL_LOG, "datetime") as dt_mock:
            dt_mock.now.return_value = recall_ts
            dt_mock.fromisoformat = datetime.fromisoformat
            self.assertTrue(RECALL_LOG.append_mem_recall(
                self.kb_home, cwd=str(self.workspace), query="青铜门答案", top_scores=[0.91],
                injected=[1], session_id="agy:cap-sess-1", channel="agy", source_host="agy",
            ))

        transcript = self.root / "brain" / "cap-sess-1" / ".system_generated" / "logs" / "transcript.jsonl"
        agy_rows = [
            {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-03T07:00:10Z", "content": f"<USER_REQUEST>{SAMPLE_ID_36109}</USER_REQUEST>"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-03T07:00:15Z", "content": SAMPLE_ID_35945},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-03T07:00:20Z", "content": "NO_REPLY"},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-03T07:00:25Z", "content": "ORCA:ITEMS #59 active\nTERM_STATUS=ready"},
            {"step_index": 5, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-03T07:00:30Z", "content": f"<USER_REQUEST>{SAMPLE_PREMORTEM1_FENCE}</USER_REQUEST>"},
            {"step_index": 6, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-03T07:01:00Z", "content": "[Your MEMORY.md changed]\n<<<\nmem note\n>>>\n\n答案是 **42**"},
        ]
        _write_lf(transcript, "\n".join(json.dumps(r, ensure_ascii=False) for r in agy_rows) + "\n")

        receipt: dict[str, object] = {}
        inserted = MEM_CAPTURE.run(
            {"client": "agy", "session_id": "cap-sess-1", "cwd": str(self.workspace), "transcript_path": str(transcript), "prompt": SAMPLE_ID_36109_MULTILINE},
            home=self.kb_home, include_user_from_transcript=True, hygiene_out=receipt,
        )
        self.assertEqual(inserted, 1)
        stored = self._stored_rows()
        self.assertEqual(len(stored), 2)
        self.assertEqual(stored[1], ("user", SAMPLE_PREMORTEM1_FENCE))
        self.assertEqual(receipt["stripped"], 3)
        self.assertEqual(receipt["skipped_by_reason"], {"empty_after_envelope_strip": 2, "transition_blurb": 1, "no_reply": 1, "machine_status_header": 1})

        adopt_rows = [json.loads(ln) for ln in (self.kb_home / "mem-adoption-log.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(adopt_rows), 1)
        self.assertEqual((adopt_rows[0]["verdict"], adopt_rows[0]["matched_by"]), ("adopted", "answer_token"))

        health_rows = [json.loads(ln) for ln in (self.kb_home / "mem-adoption-health.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        hygiene_events = [r for r in health_rows if r.get("status") == "ingest_hygiene"]
        self.assertEqual(len(hygiene_events), 1)
        self.assertEqual(hygiene_events[0]["skipped_by_reason"], receipt["skipped_by_reason"])

    def test_agy_harvest_blocks_pollution_and_reports_ingest_hygiene_receipt(self) -> None:
        brain_root = self.root / "agy-brain"
        transcript = brain_root / "conv-hyg-1" / ".system_generated" / "logs" / "transcript.jsonl"
        rows = [
            {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-03T07:00:00Z", "content": f"<USER_REQUEST>{SAMPLE_ID_36109}</USER_REQUEST>"},
            {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-03T07:00:05Z", "content": SAMPLE_ID_35945},
            {"step_index": 3, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-03T07:00:10Z", "content": "NO_REPLY"},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-03T07:00:15Z", "content": "ORCA:ITEMS #59\nTERM_EXIT_CODE=0"},
            {"step_index": 5, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-03T07:00:20Z", "content": f"<USER_REQUEST>[Orca: active chats]\n\n{SAMPLE_PREMORTEM1_PROSE}</USER_REQUEST>"},
            {"step_index": 6, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-12-03T07:00:25Z", "content": "根因结论: 已通过边界锚定过滤所有入库污染，保留正文引用与代码块。"},
        ]
        _write_lf(transcript, "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")

        summary = AGY_HARVEST.harvest(roots=[brain_root], days=0, db_path=self.db_path, state_path=self.kb_home / "agy-harvest-state.json", kb_dir=self.kb_home)
        self.assertEqual(summary["entries_inserted"], 2)
        self.assertEqual(summary["ingest_hygiene"], {"stripped": 2, "skipped_by_reason": {"empty_after_envelope_strip": 1, "transition_blurb": 1, "no_reply": 1, "machine_status_header": 1}})
        stored = self._stored_rows()
        self.assertEqual(len(stored), 2)
        self.assertEqual(stored[0], ("user", SAMPLE_PREMORTEM1_PROSE))
        self.assertIn("根因结论", stored[1][1])

    def test_codex_harvest_blocks_pollution_records_dict_receipt_and_keeps_scalar_cli_stdout(self) -> None:
        rollout = self.root / "rollout-2026-12-03T07-00-00-00000000-0000-7000-8000-000000000001.jsonl"
        meta = json.dumps({"timestamp": "2026-12-03T07:00:00Z", "type": "session_meta", "payload": {"id": "codex-hyg-1", "cwd": str(self.workspace)}}, ensure_ascii=False)
        lines = [
            meta,
            _codex_msg(SAMPLE_ID_36109, role="user"),
            _codex_msg(SAMPLE_ID_35945, role="assistant"),
            _codex_msg("NO_REPLY", role="assistant"),
            _codex_msg("ORCA:ITEMS #59\nTERM_READY=1", role="assistant"),
            _codex_msg(f"{SAMPLE_ID_36109}\n\n{SAMPLE_PREMORTEM1_FENCE}", role="user"),
            _codex_msg("根因结论: Codex harvest 在入库前已剥离边缘信封并保留代码块。", role="assistant"),
        ]
        _write_lf(rollout, "\n".join(lines) + "\n")

        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.kb_home)}), \
             mock.patch.object(CODEX_HARVEST, "rollout_files", return_value=[rollout]):
            counters = CODEX_HARVEST.run(7, dry_run=False)

        self.assertEqual(counters["new_entries"], 2)
        self.assertEqual(counters["ingest_hygiene"], {"stripped": 2, "skipped_by_reason": {"empty_after_envelope_strip": 1, "transition_blurb": 1, "no_reply": 1, "machine_status_header": 1}})
        stored = self._stored_rows()
        self.assertEqual(len(stored), 2)
        self.assertEqual(stored[0], ("user", SAMPLE_PREMORTEM1_FENCE))
        self.assertIn("根因结论", stored[1][1])

        buf = io.StringIO()
        with mock.patch.object(CODEX_HARVEST, "run", return_value=counters), \
             mock.patch.object(sys, "argv", ["codex-harvest.py", "--days", "7"]), \
             redirect_stdout(buf):
            self.assertEqual(CODEX_HARVEST.main(), 0)
        stdout = buf.getvalue().strip()
        self.assertNotIn("ingest_hygiene=", stdout)
        self.assertIn("new_entries=2", stdout)


class TestSameSessionActiveWindowDedupAndLegacyShield(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0132-dedup-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.kb_home, self.workspace = self.root / "kb", self.root / "demo"
        self.kb_home.mkdir()
        self.workspace.mkdir()
        self.db_path = MEMORY.initialize(self.kb_home / "memory.db")
        self.now = datetime(2026, 12, 3, 7, 30, 0, tzinfo=timezone.utc)

    def test_premortem3_filter_same_session_recent_window_cap_tz_and_exemptions(self) -> None:
        candidates: list[dict[str, object]] = []
        for idx in range(1, 16):
            base_dt = self.now - timedelta(minutes=16 - idx)
            ts = base_dt.astimezone(timezone(timedelta(hours=8))).isoformat() if idx % 2 == 1 else base_dt.isoformat()
            sid = "agy:sess-active" if idx % 2 == 1 else "agy_sess-active"
            candidates.append({"id": idx, "session_id": sid, "source_host": "agy", "role": "assistant", "ts": ts, "content": f"Recent turn {idx}"})
        candidates.extend([
            {"id": 101, "session_id": "agy:sess-active", "source_host": "agy", "role": "summary", "ts": (self.now - timedelta(minutes=2)).isoformat(), "content": "Pre-compaction summary"},
            {"id": 102, "session_id": "agy:sess-active", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(minutes=30, seconds=1)).isoformat(), "content": "Just outside 30m window"},
            {"id": 103, "session_id": "agy:sess-active", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(hours=3)).isoformat(), "content": "3h old architecture decision"},
            {"id": 104, "session_id": "agy:sess-active", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(days=2)).isoformat(), "content": "Cross-day architecture decision"},
            {"id": 105, "session_id": "agy:other-session", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(minutes=1)).isoformat(), "content": "Cross-session recent decision"},
            {"id": 106, "session_id": "codex:sess-active", "source_host": "codex", "role": "assistant", "ts": (self.now - timedelta(minutes=1)).isoformat(), "content": "Different host same raw id"},
        ])

        kept, dropped = MEM_FILTER.filter_same_session_recent_candidates(
            candidates, "agy:sess-active", source_host="agy", now=self.now, window_minutes=30, max_recent=12,
        )
        self.assertEqual((dropped, [item["id"] for item in kept]), (12, [1, 2, 3, 101, 102, 103, 104, 105, 106]))

        recent_item = {
            "id": 201, "project": "demo", "session_id": "agy:sess-active", "source_host": "agy", "role": "assistant",
            "ts": (self.now - timedelta(minutes=4)).isoformat(), "score": 0.91,
            "content": "架构排查结论: SQLite WAL 并发锁死需要显式配置 busy_timeout=5000。",
        }
        summary_item = {
            "id": 202, "project": "demo", "session_id": "agy:sess-active", "source_host": "agy", "role": "summary",
            "ts": (self.now - timedelta(minutes=2)).isoformat(), "score": 0.89,
            "content": "会话压缩摘要: SQLite WAL 并发锁死必须保留 busy_timeout=5000 与只读连接。",
        }
        self.assertEqual([x["id"] for x in MEM_RECALL.select_recall_items("SQLite WAL busy_timeout 并发锁死", "demo", [recent_item], home=self.kb_home)], [201])
        self.assertEqual(
            [x["id"] for x in MEM_RECALL.select_recall_items(
                "SQLite WAL busy_timeout 并发锁死", "demo", [recent_item, summary_item],
                home=self.kb_home, session_id="agy:sess-active", source_host="agy", now=self.now,
            )],
            [202],
        )

    def test_e2e_mem_recall_collect_suppresses_recent_and_legacy_pollution_while_keeping_summary_and_old_decisions(self) -> None:
        self.assertEqual(
            (MEM_IPC.SCHEMA, len(MEM_IPC._REQ_KEYS), len(MEM_IPC._RESP_KEYS), len(RECALL_LOG.VALID_DROP_REASONS)),
            ("sulde-mem-recall-ipc-v1", 13, 9, 16),
        )
        rows = [
            {
                "project": "demo", "session_id": "agy:sess-e2e", "source_host": "agy", "role": "assistant",
                "ts": (self.now - timedelta(minutes=idx)).isoformat(),
                "content": f"同会话最近第 {idx} 轮排查 SQLite WAL busy_timeout 并发锁死参数细节。",
            }
            for idx in range(1, 9)
        ]
        rows.extend([
            {"project": "demo", "session_id": "agy:legacy-1", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(days=1)).isoformat(), "content": "[Your MEMORY.md changed]\nAdded: <<< - 2026-12-02: SQLite WAL busy_timeout 并发锁死 >>>"},
            {"project": "demo", "session_id": "agy:legacy-2", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(days=1)).isoformat(), "content": "Added: <<< - 2026-12-02: SQLite WAL busy_timeout 并发锁死未闭合截断行"},
            {"project": "demo", "session_id": "agy:legacy-3", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(days=1)).isoformat(), "content": "ORCA:ITEMS #59 SQLite WAL busy_timeout 并发锁死"},
            {"project": "demo", "session_id": "agy:legacy-4", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(days=1)).isoformat(), "content": "正在核对 SQLite WAL 并发清单，准备进入下一阶段。"},
            {"project": "demo", "session_id": "agy:sess-e2e", "source_host": "agy", "role": "summary", "ts": (self.now - timedelta(minutes=5)).isoformat(), "content": "压缩前摘要结论: SQLite WAL 模式必须显式配置 busy_timeout=5000 防止并发锁死。"},
            {"project": "demo", "session_id": "agy:sess-e2e", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(hours=3)).isoformat(), "content": "架构决策: SQLite WAL 并发锁死必须通过 busy_timeout=5000 与独立只读连接解决。"},
            {"project": "demo", "session_id": "agy:other-conv", "source_host": "agy", "role": "assistant", "ts": (self.now - timedelta(minutes=2)).isoformat(), "content": "跨会话决策: SQLite WAL 并发锁死恢复策略已验证 busy_timeout=5000。"},
        ])
        _seed_raw_rows(self.db_path, rows)

        req_payload = {"prompt": "修复 SQLite WAL busy_timeout 并发锁死问题", "cwd": str(self.workspace), "session_id": "agy:sess-e2e", "client": "agy"}
        with mock.patch.object(MEM_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not run")):
            lines1 = MEM_RECALL.collect(req_payload, home=self.kb_home, now=self.now)
            lines2 = MEM_RECALL.collect(req_payload, home=self.kb_home, now=self.now)
        self.assertEqual((len(lines1), len(lines2)), (2, 1))
        all_recalled = "\n".join(lines1 + lines2)
        for forbidden_id in range(1, 13):
            self.assertNotIn(f"id={forbidden_id} ", all_recalled)
        for required_id in (13, 14, 15):
            self.assertIn(f"id={required_id} ", all_recalled)

    def test_recent_only_logs_dedup_suppressed_and_legacy_polluted_only_logs_trivial_or_noise(self) -> None:
        kb_a, kb_b = self.root / "kb-a", self.root / "kb-b"
        kb_a.mkdir()
        kb_b.mkdir()
        _seed_raw_rows(MEMORY.initialize(kb_a / "memory.db"), [{
            "project": "demo", "session_id": "agy:only-recent", "source_host": "agy", "role": "assistant",
            "ts": (self.now - timedelta(minutes=3)).isoformat(), "content": "当前会话刚讨论的 QuantumFluxCache 过期策略细节。",
        }])
        _seed_raw_rows(MEMORY.initialize(kb_b / "memory.db"), [{
            "project": "demo", "session_id": "agy:legacy-only", "source_host": "agy", "role": "assistant",
            "ts": (self.now - timedelta(days=2)).isoformat(), "content": "Added: <<< - 2026-12-01: NebulaMatrixSync 配置更新记录 >>>",
        }])
        with mock.patch.object(MEM_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not run")):
            res_a = MEM_RECALL.collect({"prompt": "查看 QuantumFluxCache 过期策略细节", "cwd": str(self.workspace), "session_id": "agy:only-recent", "client": "agy"}, home=kb_a, now=self.now)
            res_b = MEM_RECALL.collect({"prompt": "查看 NebulaMatrixSync 配置更新记录", "cwd": str(self.workspace), "session_id": "agy:cur-b", "client": "agy"}, home=kb_b, now=self.now)
        self.assertEqual((res_a, res_b), ([], []))
        row_a = json.loads((kb_a / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        row_b = json.loads((kb_b / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((row_a["injected"], row_a["drop_reason"]), ([], "dedup_suppressed"))
        self.assertEqual((row_b["injected"], row_b["drop_reason"]), ([], "trivial_or_noise"))
        self.assertTrue(RECALL_LOG.validate_current_recall_record(row_a))
        self.assertTrue(RECALL_LOG.validate_current_recall_record(row_b))


if __name__ == "__main__":
    unittest.main()
