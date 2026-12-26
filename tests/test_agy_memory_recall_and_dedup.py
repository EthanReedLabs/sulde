"""Comprehensive tests for AGY Stop capture, PreInvocation recall, fingerprint dedup, and read-only precision."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from sulde.loader import load_module
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import open_regular_lock

ROOT = Path(__file__).resolve().parents[1]
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_test_ac12_agy_adapter")
AGY_DEDUP = AGY_ADAPTER.agy_dedup
KB_RECALL = AGY_ADAPTER.kb_recall
MEM_RECALL = AGY_ADAPTER.mem_recall
MEM_CAPTURE = AGY_ADAPTER.mem_capture
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="sulde_test_ac12_recall_log")
MEMORY = load_module(ROOT / "tools" / "kb-index" / "memory.py", name="sulde_test_ac12_memory")
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_test_ac12_event_observer")

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision", "permissionDecisionReason", "updatedInput", "continue", "stopReason",
})


def _collect_keys(obj: object) -> set[str]:
    if isinstance(obj, dict):
        keys = set(obj.keys())
        for val in obj.values():
            keys |= _collect_keys(val)
        return keys
    if isinstance(obj, list):
        keys: set[str] = set()
        for item in obj:
            keys |= _collect_keys(item)
        return keys
    return set()


def _injected_text(resp: dict) -> str:
    steps = resp.get("injectSteps") or []
    return "\n".join(
        str((step.get("systemMessage") or {}).get("systemMessage") or "")
        for step in steps
        if isinstance(step, dict)
    )


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


class AgyMemoryCaptureStopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-agy-ac1-stop-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "kb"
        self.decoy_kb_home = self.root / "decoy-kb"
        self.workspace = self.root / "workspace"
        for d in (self.home, self.kb_home, self.decoy_kb_home, self.workspace):
            d.mkdir(parents=True, exist_ok=True)
        self.db_path = MEMORY.initialize(self.kb_home / "memory.db")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "SULDE_HOME": str(self.root / "sulde"),
                "SULDE_KB_HOME": str(self.decoy_kb_home),
                "SULDE_HOST_PROVIDER": "agy",
                "SULDE_NOTIFY": "off",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _rows(self) -> list[tuple[str, str, str, str]]:
        with closing(sqlite3.connect(self.db_path)) as conn:
            return conn.execute(
                "SELECT session_id, source_host, role, content FROM mem_entries ORDER BY id"
            ).fetchall()

    def _offset(self, transcript: Path) -> int:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            return MEMORY.capture_offset(conn, str(transcript))

    def test_stop_captures_user_and_assistant_with_agy_host_and_offset_idempotency(self) -> None:
        transcript = self.root / "brain" / "conv-stop-1" / ".system_generated" / "logs" / "transcript.jsonl"
        rows = [
            {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-11-29T08:00:00Z",
             "content": "<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA><USER_REQUEST>Please inspect SQLite WAL locking behavior on Windows.</USER_REQUEST>"},
            {"step_index": 2, "type": "SYSTEM_MESSAGE", "source": "SYSTEM", "created_at": "2026-11-29T08:00:01Z",
             "content": "Internal system prompt must be dropped completely."},
            {"step_index": 3, "type": "GENERIC", "source": "TOOL", "created_at": "2026-11-29T08:00:02Z",
             "content": "Generic tool noise must be dropped completely."},
            {"step_index": 4, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-11-29T08:00:05Z",
             "content": "Verified SQLite busy_timeout and OS lock retry behavior cleanly on Windows."},
        ]
        _write_lf(transcript, "\n".join(json.dumps(r) for r in rows) + "\n")
        payload = {"conversationId": "conv-stop-1", "workspacePath": str(self.workspace), "transcriptPath": str(transcript)}
        res1 = AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home)
        self.assertEqual(res1, {"decision": ""})
        self.assertFalse(_collect_keys(res1) & FORBIDDEN_VETO_KEYS)

        stored = self._rows()
        self.assertEqual(len(stored), 2)
        self.assertEqual(stored[0], ("agy:conv-stop-1", "agy", "user", "Please inspect SQLite WAL locking behavior on Windows."))
        self.assertEqual(stored[1], ("agy:conv-stop-1", "agy", "assistant", "Verified SQLite busy_timeout and OS lock retry behavior cleanly on Windows."))
        self.assertEqual(self._offset(transcript), transcript.stat().st_size)
        self.assertFalse((self.decoy_kb_home / "memory.db").exists())

        res2 = AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home)
        self.assertEqual(res2, {"decision": ""})
        self.assertEqual(len(self._rows()), 2)

        extra = {
            "step_index": 5, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-11-29T08:01:00Z",
            "content": "Added regression tests verifying offset idempotency across Stop hooks.",
        }
        with transcript.open("ab") as handle:
            handle.write((json.dumps(extra) + "\n").encode("utf-8"))
        self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
        self.assertEqual(len(self._rows()), 3)
        self.assertEqual(self._offset(transcript), transcript.stat().st_size)

    def test_stop_hydrates_truncated_fields_across_incremental_offset(self) -> None:
        logs = self.root / "brain" / "conv-trunc" / ".system_generated" / "logs"
        compact, full = logs / "transcript.jsonl", logs / "transcript_full.jsonl"
        r1 = {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-11-29T08:00:00Z",
              "content": "<USER_REQUEST>First turn prompt stored before truncation test.</USER_REQUEST>"}
        r2 = {"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "created_at": "2026-11-29T08:00:05Z",
              "content": "First turn reply completed cleanly before second turn."}
        _write_lf(compact, "\n".join(json.dumps(r) for r in (r1, r2)) + "\n")
        _write_lf(full, "\n".join(json.dumps(r) for r in (r1, r2)) + "\n")
        payload = {"conversationId": "conv-trunc", "workspacePath": str(self.workspace), "transcriptPath": str(compact)}
        self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
        self.assertEqual(len(self._rows()), 2)

        r3_compact = {"step_index": 3, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "truncated preview...",
                      "truncated_fields": ["content"], "created_at": "2026-11-29T08:01:00Z"}
        r3_full = {**r3_compact, "content": "Resolved complete line-3 full response hydrated from transcript_full.jsonl.", "truncated_fields": []}
        with compact.open("ab") as h1, full.open("ab") as h2:
            h1.write((json.dumps(r3_compact) + "\n").encode("utf-8"))
            h2.write((json.dumps(r3_full) + "\n").encode("utf-8"))
        self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
        stored = self._rows()
        self.assertEqual(len(stored), 3)
        self.assertEqual(stored[2][3], "Resolved complete line-3 full response hydrated from transcript_full.jsonl.")

    def test_stop_handles_missing_empty_malformed_and_partial_transcript_fail_soft(self) -> None:
        missing = self.root / "does-not-exist.jsonl"
        self.assertEqual(AGY_ADAPTER.handle_event("Stop", {"conversationId": "conv-miss", "workspacePath": str(self.workspace), "transcriptPath": str(missing)}, home=self.kb_home), {"decision": ""})
        self.assertEqual(self._rows(), [])

        empty = self.root / "empty.jsonl"
        _write_lf(empty, "")
        self.assertEqual(AGY_ADAPTER.handle_event("Stop", {"conversationId": "conv-empty", "workspacePath": str(self.workspace), "transcriptPath": str(empty)}, home=self.kb_home), {"decision": ""})
        self.assertEqual(self._rows(), [])

        mixed = self.root / "mixed.jsonl"
        bad_line = "{malformed secret token must never leak}\n"
        good_line = json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Valid assistant conclusion right after a damaged line.", "created_at": "2026-11-29T08:02:00Z"}) + "\n"
        partial = json.dumps({"step_index": 2, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "Unfinished trailing record still streaming to disk.", "created_at": "2026-11-29T08:02:10Z"})
        cut = len(partial) // 2
        _write_lf(mixed, bad_line + good_line + partial[:cut])

        payload = {"conversationId": "conv-mixed", "workspacePath": str(self.workspace), "transcriptPath": str(mixed)}
        self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
        self.assertEqual(len(self._rows()), 1)
        self.assertEqual(self._offset(mixed), len((bad_line + good_line).encode("utf-8")))

        health_text = (self.kb_home / "mem-adoption-health.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("malformed secret token", health_text)
        health_rows = [json.loads(line) for line in health_text.splitlines() if line.strip()]
        self.assertTrue(any(r.get("status") == "source_parse_error" and r.get("complete_line_errors") == 1 for r in health_rows))

        with mixed.open("ab") as handle:
            handle.write((partial[cut:] + "\n").encode("utf-8"))
        self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
        self.assertEqual(len(self._rows()), 2)
        self.assertEqual(self._offset(mixed), mixed.stat().st_size)

    def test_stop_refuses_symlink_transcript_and_handles_locked_db_fail_soft(self) -> None:
        transcript = self.root / "safe-transcript.jsonl"
        _write_lf(
            transcript,
            json.dumps({
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "content": "Symlink guard must refuse reparse points cleanly.",
                "created_at": "2026-11-29T08:03:00Z",
            }) + "\n",
        )
        payload = {"conversationId": "conv-sym", "workspacePath": str(self.workspace), "transcriptPath": str(transcript)}
        with mock.patch.object(MEM_CAPTURE._PATH_GUARD, "is_reparse_or_symlink", side_effect=lambda p: p == transcript):
            res = AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home)
        self.assertEqual(res, {"decision": ""})
        self.assertEqual(self._rows(), [])

        # Locked DB fails soft cleanly within bounded timeout and logs to isolated kb_home only.
        blocker = sqlite3.connect(self.db_path, isolation_level=None)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            res_locked = AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home)
            self.assertEqual(res_locked, {"decision": ""})
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()
        self.assertFalse((self.decoy_kb_home / "mem-adoption-health.jsonl").exists())
        health_rows = [
            json.loads(line)
            for line in (self.kb_home / "mem-adoption-health.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertTrue(any(r.get("status") == "capture_failed" for r in health_rows))

        # Recovery after lock release succeeds cleanly.
        self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
        self.assertEqual(len(self._rows()), 1)

    def test_stop_bounded_read_caps_records_and_resumes_cleanly(self) -> None:
        transcript = self.root / "many.jsonl"
        lines = [
            json.dumps({
                "step_index": idx,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "content": f"Bounded capture test message number {idx} with durable content.",
                "created_at": f"2026-11-29T08:04:{idx:02d}Z",
            })
            for idx in range(1, 6)
        ]
        _write_lf(transcript, "\n".join(lines) + "\n")
        payload = {"conversationId": "conv-bound", "workspacePath": str(self.workspace), "transcriptPath": str(transcript)}
        with mock.patch.object(MEM_CAPTURE, "MAX_SCAN_RECORDS", 2):
            self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
            self.assertEqual(len(self._rows()), 2)
            self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
            self.assertEqual(len(self._rows()), 4)
            self.assertEqual(AGY_ADAPTER.handle_event("Stop", payload, home=self.kb_home), {"decision": ""})
            self.assertEqual(len(self._rows()), 5)
            self.assertEqual(self._offset(transcript), transcript.stat().st_size)


class AgyPreInvocationRecallAndDedupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-agy-ac12-pre-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "kb"
        self.workspace = self.root / "workspace"
        for d in (self.home, self.kb_home, self.workspace):
            d.mkdir(parents=True, exist_ok=True)
        (self.workspace / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")
        src_dir = self.workspace / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "main.py").write_text("def main_status():\n    return 'ok'\n", encoding="utf-8")
        (src_dir / "config.py").write_text("def load_config():\n    return {}\n", encoding="utf-8")
        (src_dir / "alpha.py").write_text("def parse_alpha(x):\n    return x\n", encoding="utf-8")
        (src_dir / "beta.py").write_text("def parse_beta(x):\n    return x\n", encoding="utf-8")
        (src_dir / "common_helper.py").write_text("def parse_alpha(x):\n    return x\ndef parse_beta(x):\n    return x\n", encoding="utf-8")
        self.db_path = MEMORY.initialize(self.kb_home / "memory.db")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "SULDE_HOME": str(self.root / "sulde"),
                "SULDE_KB_HOME": str(self.kb_home),
                "SULDE_HOST_PROVIDER": "agy",
                "SULDE_NOTIFY": "off",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_pre_invocation_auto_kb_and_mem_recall_once_per_turn_with_agy_identity(self) -> None:
        kb_items = [{
            "doc_id": "kb-agy-1",
            "title": "SQLite Lock Contention Playbook",
            "source_path": "knowledge/sqlite-lock.md",
            "platform": "none",
            "score": 0.92,
            "applicability": "apply",
            "evidence_status": "verified",
            "role": "route_positive",
        }]
        mem_items = [{
            "id": 77,
            "project": MEM_RECALL.project_name(str(self.workspace)),
            "session_id": "agy:prev-conv",
            "source_host": "agy",
            "role": "assistant",
            "content": "Previously verified SQLite busy_timeout=1500 prevents Stop hook timeout on Windows.",
            "ts": "2026-11-28T10:00:00Z",
            "score": 0.88,
        }]
        kb_res = KB_RECALL.kb_cli.CliResult("ok", stdout=json.dumps(kb_items, ensure_ascii=False))
        mem_res = MEM_RECALL.kb_cli.CliResult("ok", stdout=json.dumps(mem_items, ensure_ascii=False))
        calls: list[str] = []

        def fake_run_cli(_root, _home, subcommand, _args, **_kwargs):
            calls.append(subcommand)
            if subcommand == "search":
                return kb_res
            if subcommand == "mem-search":
                return mem_res
            raise AssertionError(f"unexpected subcommand: {subcommand}")

        with mock.patch.object(KB_RECALL.kb_cli, "run_cli", side_effect=fake_run_cli), \
             mock.patch.object(MEM_RECALL, "_associations", return_value=[]):
            # Turn 1 Step 1
            out1 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-recall-1",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "invocationNum": 1,
                    "lastUserInput": "修复 sqlite 锁竞争与 schema 迁移问题",
                },
                home=self.kb_home,
            )
            text1 = _injected_text(out1)
            self.assertIn("[sulde-kb]", text1)
            self.assertIn("kb-agy-1", text1)
            self.assertIn("[sulde-mem]", text1)
            self.assertIn("id=77", text1)
            self.assertEqual(calls.count("search"), 1)
            self.assertEqual(calls.count("mem-search"), 1)

            # Turn 1 Step 2 (same turn_initial_steps + same prompt -> recall MUST NOT repeat)
            out2 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-recall-1",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "invocationNum": 2,
                    "lastUserInput": "修复 sqlite 锁竞争与 schema 迁移问题",
                },
                home=self.kb_home,
            )
            text2 = _injected_text(out2)
            self.assertNotIn("[sulde-kb]", text2)
            self.assertNotIn("[sulde-mem]", text2)
            self.assertEqual(calls.count("search"), 1)
            self.assertEqual(calls.count("mem-search"), 1)

            # Check recall-log.jsonl: strictly 2 rows (1 kb + 1 mem), both attributed to agy
            log_path = self.kb_home / RECALL_LOG.LOG_FILENAME
            log_rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(log_rows), 2)
            by_source = {row["source"]: row for row in log_rows}
            self.assertEqual(by_source["kb"]["source_host"], "agy")
            self.assertEqual(by_source["kb"]["injected"], ["kb-agy-1"])
            self.assertEqual(RECALL_LOG.classify_recall_source(by_source["kb"]), "kb")
            self.assertTrue(RECALL_LOG.validate_current_recall_record(by_source["kb"]))
            self.assertEqual(by_source["mem"]["source_host"], "agy")
            self.assertEqual(by_source["mem"]["channel"], "agy")
            self.assertEqual(by_source["mem"]["injected"], [77])
            self.assertEqual(RECALL_LOG.classify_recall_source(by_source["mem"]), "mem")
            self.assertTrue(RECALL_LOG.validate_current_recall_record(by_source["mem"]))

            # Verify event_observer attributes provider="agy" on both rows.
            dummy_src = EVENT_OBSERVER.EventSource(
                root=self.kb_home, path=log_path, logical_name="recall-log.jsonl",
                kind="recall_log", adapter=EVENT_OBSERVER.adapt_recall,
            )
            for idx, row in enumerate(log_rows, start=1):
                ev = EVENT_OBSERVER.adapt_recall(row, dummy_src, idx)
                self.assertEqual(ev["provider"], "agy")

            # Turn 2 Step 1 (new initialNumSteps + new prompt -> recall executes once for Turn 2)
            AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-recall-1",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 5,
                    "invocationNum": 3,
                    "lastUserInput": "实现 agy hook 状态文件过期清理逻辑",
                },
                home=self.kb_home,
            )
            self.assertEqual(calls.count("search"), 2)
            self.assertEqual(calls.count("mem-search"), 2)

    def test_pre_invocation_recall_noise_skip_budget_truncation_and_fail_soft(self) -> None:
        # 1) Noise prompt skips recall search CLI
        with mock.patch.object(KB_RECALL.kb_cli, "run_cli") as kb_run, \
             mock.patch.object(MEM_RECALL.kb_cli, "run_cli") as mem_run:
            AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-noise-1",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "lastUserInput": "继续",
                },
                home=self.kb_home,
            )
            kb_run.assert_not_called()
            mem_run.assert_not_called()

        # 2) Budget truncation keeps P1 advisory and marks P2 recall truncation visibly
        huge_kb = ["[sulde-kb] " + ("K" * 2800)]
        huge_mem = ["[sulde-mem] " + ("M" * 2800)]
        with mock.patch.object(KB_RECALL, "collect", return_value=huge_kb), \
             mock.patch.object(MEM_RECALL, "collect", return_value=huge_mem):
            out = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-budget-1",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "lastUserInput": "检查 sqlite 迁移性能指标",
                },
                home=self.kb_home,
            )
        text = _injected_text(out)
        self.assertLessEqual(len(text), AGY_ADAPTER.MAX_DELIVERY_CHARS)
        self.assertIn("[Sulde advisory-v1]", text)
        self.assertIn("[sulde-truncated:", text)

        # 3) Recall exceptions fail soft without crashing PreInvocation
        with mock.patch.object(KB_RECALL, "collect", side_effect=RuntimeError("kb timeout")), \
             mock.patch.object(MEM_RECALL, "collect", side_effect=OSError("mem unavailable")):
            out_err = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-failsoft-1",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "lastUserInput": "查看 main 分支状态",
                },
                home=self.kb_home,
            )
        self.assertIn("[Sulde advisory-v1]", _injected_text(out_err))
        self.assertEqual(out_err.get("terminationBehavior"), "")

    def test_pre_invocation_fingerprint_dedup_policy_compact_risk_and_issues(self) -> None:
        conv_id = "conv-dedup-1"
        with mock.patch.object(KB_RECALL, "collect", return_value=[]), \
             mock.patch.object(MEM_RECALL, "collect", return_value=[]):
            # SessionStart emits COMPACT
            out_start = AGY_ADAPTER.handle_event(
                "SessionStart",
                {"conversationId": conv_id, "workspacePath": str(self.workspace)},
                home=self.kb_home,
            )
            self.assertIn("Sulde 主动确认协议", _injected_text(out_start))

            # First PreInvocation delivers ANCHOR + 目标对齐
            out1 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": conv_id, "workspacePath": str(self.workspace), "initialNumSteps": 0, "lastUserInput": "查看 main 分支状态"},
                home=self.kb_home,
            )
            t1 = _injected_text(out1)
            self.assertIn("[Sulde advisory-v1]", t1)
            self.assertIn("[Sulde 目标对齐]", t1)
            self.assertNotIn("[Sulde 主动诊断", t1)
            self.assertNotIn("[Sulde 主动复用辅助", t1)

            # Second PreInvocation with unchanged fingerprint suppresses both
            out2 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": conv_id, "workspacePath": str(self.workspace), "initialNumSteps": 0, "lastUserInput": "查看 main 分支状态"},
                home=self.kb_home,
            )
            self.assertEqual(out2, {"terminationBehavior": ""})

            # Next read-only turn with unchanged policy tier still suppresses advisory + goal
            out3 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": conv_id, "workspacePath": str(self.workspace), "initialNumSteps": 4, "lastUserInput": "inspect main status"},
                home=self.kb_home,
            )
            self.assertEqual(out3, {"terminationBehavior": ""})

            # Compaction flag forces immediate COMPACT + goal re-delivery
            compact_dir = self.kb_home / "advisory" / "compacted"
            compact_dir.mkdir(parents=True, exist_ok=True)
            flag = compact_dir / f"{hashlib.sha256(conv_id.encode('utf-8')).hexdigest()}.flag"
            flag.write_text("1", encoding="utf-8")
            out_compact = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": conv_id, "workspacePath": str(self.workspace), "initialNumSteps": 4, "lastUserInput": "inspect main status"},
                home=self.kb_home,
            )
            t_compact = _injected_text(out_compact)
            self.assertIn("Sulde 主动确认协议", t_compact)
            self.assertIn("[Sulde 目标对齐]", t_compact)

            # Verbose policy tier change (COMPACT -> GUIDANCE full) re-delivers immediately
            with mock.patch.dict(os.environ, {"SULDE_VERBOSE_GUIDANCE": "1"}, clear=False):
                out_full = AGY_ADAPTER.handle_event(
                    "PreInvocation",
                    {"conversationId": conv_id, "workspacePath": str(self.workspace), "initialNumSteps": 4, "lastUserInput": "inspect main status"},
                    home=self.kb_home,
                )
            self.assertIn("PreToolUse 提示发生在调用发起后", _injected_text(out_full))

            # Risk signal change delivers [Sulde 风险提示] + advisory immediately
            out_risk = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 6,
                    "lastUserInput": "清理临时目录",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/old"}, "id": "rc-1"},
                },
                home=self.kb_home,
            )
            t_risk = _injected_text(out_risk)
            self.assertIn("[Sulde 风险提示", t_risk)
            self.assertIn("[Sulde advisory-v1]", t_risk)

            # task_issue_delivery is NEVER suppressed even on unchanged step
            fake_token = {"notification": {"boundary_key": "b-9"}, "items": [{"issue_id": "i1", "occurrence_id": "o1"}]}
            with mock.patch.object(
                AGY_ADAPTER,
                "guardian_evaluate",
                return_value={
                    "context": "[Sulde 问题提示] 存在待处理问题",
                    "delivery": fake_token,
                    "segments": {
                        "issues": "[Sulde 问题提示] 存在待处理问题",
                        "guidance": "",
                        "guidance_tier": "",
                        "guidance_reason": "",
                        "risk": "",
                        "checkpoint": "",
                        "goal": "",
                        "diagnosis": "",
                        "reuse": "",
                    },
                },
            ), mock.patch.object(AGY_ADAPTER.task_issue_delivery, "finish") as finish_mock:
                out_issue = AGY_ADAPTER.handle_event(
                    "PreInvocation",
                    {"conversationId": conv_id, "workspacePath": str(self.workspace), "initialNumSteps": 6, "lastUserInput": "inspect main status"},
                    home=self.kb_home,
                )
                self.assertIn("[Sulde 问题提示]", _injected_text(out_issue))
                finish_mock.assert_called_once_with(fake_token)

    def test_same_turn_diag_and_reuse_dedup_and_new_edit_target_override(self) -> None:
        conv_id = "conv-edit-turn-1"
        edit_prompt = "修复 src/alpha.py 的 parse_alpha bug 并重构复用逻辑"
        with mock.patch.object(KB_RECALL, "collect", return_value=[]), \
             mock.patch.object(MEM_RECALL, "collect", return_value=[]):
            # Step 1: fires diagnosis + reuse once
            out1 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": conv_id, "workspacePath": str(self.workspace), "initialNumSteps": 0, "invocationNum": 1, "lastUserInput": edit_prompt},
                home=self.kb_home,
            )
            t1 = _injected_text(out1)
            self.assertIn("[Sulde 主动诊断", t1)
            self.assertIn("[Sulde 主动复用辅助", t1)

            # Step 2 (same turn, no new Edit/Write target): suppresses BOTH diagnosis & reuse
            out2 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": conv_id, "workspacePath": str(self.workspace), "initialNumSteps": 0, "invocationNum": 2, "lastUserInput": edit_prompt},
                home=self.kb_home,
            )
            t2 = _injected_text(out2)
            self.assertNotIn("[Sulde 主动诊断", t2)
            self.assertNotIn("[Sulde 主动复用辅助", t2)

            # Step 3 (same turn, NEW real Edit target src/beta.py): allows reuse for beta.py, still suppresses diag
            out3 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "invocationNum": 3,
                    "lastUserInput": edit_prompt,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(self.workspace / "src" / "beta.py")}, "id": "e-beta-1"},
                },
                home=self.kb_home,
            )
            t3 = _injected_text(out3)
            self.assertNotIn("[Sulde 主动诊断", t3)
            self.assertIn("[Sulde 主动复用辅助", t3)

            # Step 4 (same turn, SAME Edit target src/beta.py again): suppressed
            out4 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "invocationNum": 4,
                    "lastUserInput": edit_prompt,
                    "toolCall": {"name": "edit_file", "args": {"Path": str(self.workspace / "src" / "beta.py")}, "id": "e-beta-2"},
                },
                home=self.kb_home,
            )
            t4 = _injected_text(out4)
            self.assertNotIn("[Sulde 主动复用辅助", t4)

    def test_pure_read_only_prompts_suppress_reuse_and_diagnosis(self) -> None:
        read_only_cases = [
            "查看 main 分支状态",
            "inspect main status",
            "查看 dev 和 main 的 git status、branch 和 log",
            "检查 config.py 和当前 git log 历史",
            "解释一下 src/main.py 这段代码怎么工作的",
            "Explain how the code in src/config.py works and show branch status",
            "审计当前改动，不要修改任何代码",
            "only inspect and review main branch, do not edit or fix anything",
            "查看最近修复记录和修改历史",
        ]
        with mock.patch.object(KB_RECALL, "collect", return_value=[]), \
             mock.patch.object(MEM_RECALL, "collect", return_value=[]):
            for idx, prompt in enumerate(read_only_cases):
                with self.subTest(prompt=prompt):
                    intent = AGY_DEDUP.classify_prompt_intent({"prompt": prompt})
                    self.assertTrue(intent.is_read_only)
                    self.assertFalse(intent.allow_diagnosis)
                    self.assertFalse(intent.allow_reuse)
                    out = AGY_ADAPTER.handle_event(
                        "PreInvocation",
                        {
                            "conversationId": f"conv-ro-{idx}",
                            "workspacePath": str(self.workspace),
                            "initialNumSteps": 0,
                            "lastUserInput": prompt,
                        },
                        home=self.kb_home,
                    )
                    text = _injected_text(out)
                    self.assertNotIn("[Sulde 主动复用辅助", text)
                    self.assertNotIn("[Sulde 主动诊断", text)

            # Read toolCall with read-only prompt also stays suppressed
            out_read_tool = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-ro-tool",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "lastUserInput": "查看 src/main.py 内容",
                    "toolCall": {"name": "read_file", "args": {"Path": str(self.workspace / "src" / "main.py")}, "id": "r1"},
                },
                home=self.kb_home,
            )
            self.assertNotIn("[Sulde 主动复用辅助", _injected_text(out_read_tool))
            self.assertNotIn("[Sulde 主动诊断", _injected_text(out_read_tool))

    def test_genuine_edit_fix_debug_reuse_intents_classify_accurately(self) -> None:
        cases = [
            ({"prompt": "修复 hooks/lib/recall_log.py 的 agy 过滤 bug"}, True, True),
            ({"prompt": "实现 hooks/lib/agy_dedup.py 去重模块"}, True, True),
            ({"prompt": "Fix the regression in mem_capture.py"}, True, True),
            ({"prompt": "Refactor queue locking in agy_adapter.py"}, True, True),
            ({"prompt": "排查为什么 Stop 钩子没有写入 memory.db"}, True, False),
            ({"prompt": "Diagnose why PreInvocation repeats reminders"}, True, False),
            ({"prompt": "不要修改 main，只修复 dev 分支上的 recall_log.py"}, True, True),
            ({"prompt": "查找可复用的路径守卫辅助函数"}, False, True),
            (
                {"prompt": "查看 src/alpha.py", "tool_name": "Edit", "tool_input": {"file_path": "src/alpha.py"}},
                True,
                True,
            ),
        ]
        for payload, exp_diag, exp_reuse in cases:
            with self.subTest(payload=payload):
                intent = AGY_DEDUP.classify_prompt_intent(payload)
                self.assertFalse(intent.is_read_only)
                self.assertEqual(intent.allow_diagnosis, exp_diag)
                self.assertEqual(intent.allow_reuse, exp_reuse)

    def test_bounded_state_pruning_ttl_max_files_and_queue_lock_busy_no_nameerror(self) -> None:
        sdir = AGY_DEDUP.state_dir(self.kb_home)
        sdir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        # 5 expired files (> 7 days old) + 132 fresh files => prune down to <= 128 fresh
        for idx in range(5):
            old = sdir / f"expired-{idx:03d}.json"
            old.write_text("{}", encoding="utf-8")
            old_ts = now - AGY_DEDUP.STATE_TTL_SECONDS - 120 - idx
            os.utime(old, (old_ts, old_ts))
        for idx in range(132):
            fresh = sdir / f"fresh-{idx:03d}.json"
            fresh.write_text("{}", encoding="utf-8")
            ts = now - 500 + idx
            os.utime(fresh, (ts, ts))

        removed = AGY_DEDUP.prune_state_files(sdir, now=now)
        remaining = sorted(p.name for p in sdir.glob("*.json"))
        self.assertEqual(removed, 9)
        self.assertEqual(len(remaining), AGY_DEDUP.MAX_STATE_FILES)
        self.assertFalse(any(name.startswith("expired-") for name in remaining))
        self.assertIn("fresh-131.json", remaining)
        self.assertNotIn("fresh-000.json", remaining)

        # Queue lock contention hits BlockingIOError cleanly (never NameError on LockBusyError)
        qdir = AGY_ADAPTER._queue_dir("conv-lock-test", self.kb_home)
        qdir.mkdir(parents=True, exist_ok=True)
        lock_path = qdir / ".queue.lock"
        with open_regular_lock(lock_path, stop_at=self.kb_home) as held:
            lock_exclusive_nonblocking(held)
            try:
                with mock.patch.object(AGY_ADAPTER, "LOCK_RETRY_DEADLINE_SECONDS", 0.02):
                    self.assertIsNone(
                        AGY_ADAPTER.enqueue_pending("conv-lock-test", context="msg", delivery=None, home=self.kb_home)
                    )
                    self.assertEqual(AGY_ADAPTER.purge_stale_queue("conv-lock-test", purge_all=True, home=self.kb_home), 0)
                    self.assertEqual(AGY_ADAPTER.drain_pending_for_post_invocation("conv-lock-test", home=self.kb_home), ("", []))
            finally:
                unlock(held)


if __name__ == "__main__":
    unittest.main()
