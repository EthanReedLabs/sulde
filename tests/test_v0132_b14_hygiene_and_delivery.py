"""S1 (V1+V2) tests for Sulde v0.13.2 B-14 P1-1 (box-mail hygiene + 30m dedup) and P1-2 (readonly PostInvocation)."""

from __future__ import annotations

from contextlib import redirect_stderr
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from sulde.advisory import host_envelope as he
from sulde.advisory import problem_triage as pt
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
HYGIENE = load_module(ROOT / "tools/kb-index/memory_ingest_hygiene.py", name="b14_ingest_hygiene")
MEMORY = load_module(ROOT / "tools/kb-index/memory.py", name="b14_memory")
MEM_CAPTURE = load_module(ROOT / "hooks/lib/mem_capture.py", name="b14_mem_capture")
MEM_FILTER = load_module(ROOT / "hooks/lib/mem_recall_filter.py", name="b14_mem_filter")
PROMPT_NOISE = load_module(ROOT / "hooks/lib/prompt_noise.py", name="b14_prompt_noise")
EXEC_METHOD = load_module(ROOT / "scripts/kb/execution_method.py", name="b14_exec_method")
AGY_HARVEST = load_module(ROOT / "scripts/kb/agy-harvest.py", name="b14_agy_harvest")
DELIVERY = load_module(ROOT / "scripts/kb/task_issue_delivery.py", name="b14_task_issue_delivery")
TASK_ISSUES = load_module(ROOT / "scripts/kb/task_issues.py", name="b14_task_issues")
EVENT_OBSERVER = load_module(ROOT / "scripts/kb/event_observer.py", name="b14_event_observer")

DIVIDER = "─" * 44
ORCA_ITEMS_MAIL = (
    "──── From: ORCA:ITEMS ────\nSubject: Your owner updated (item #80)\n"
    "Your owner changed item #80 status to in_progress. Check with orca bot item show 80.\n"
    "[Payload: {\"botItems\":[{\"id\":80,\"title\":\"排查 SQLite 锁死与回归\"}]}]\n"
    f"{DIVIDER}\n[Agent mail. Status never wakes: use orca bot item show 80.]"
)
ORCA_ITEMS_GLUED = f"[Orca: active chats]{ORCA_ITEMS_MAIL}"
ORCA_ITEMS_TRUNCATED_4K = (
    "──── From: ORCA:ITEMS ────\nSubject: Your owner updated (item #80)\n"
    "Your owner changed item #80 description: 排查多副本 SQLite 锁死 bug.\n" + ("status detail line\n" * 180)
)[:4000]
TERM_BODY = (
    "Subject: Audit Summary (run-demo-01)\nDeliverables verified on dev:\n"
    "  - host_envelope.py sender branch PASS\n  - trace: <REPO>/.harness-traces/run-demo/report.md"
)
TERM_HANDOFF_MAIL = (
    f"──── From: TERM_demo_0001 (term_demo_0001) (handoff) ────\n{TERM_BODY}\n"
    "[Payload: {\"task\":\"b14\",\"status\":\"done\"}]\n[Reply: orca orchestration reply --to term_demo_0001]\n"
    f"[For your information: there is nothing to answer]\n{DIVIDER}\n"
    "[Agent mail. Status never wakes: reply via orca orchestration send.]"
)
FENCED_BOX_MAIL = f"排查日志：\n```text\n──── From: ORCA:ITEMS ────\nSubject: Your owner updated (item #80)\n{DIVIDER}\n```\n正文引用 ──── From: ORCA:ITEMS ──── 必须逐字节保留。"
UNCLOSED_FENCE_BOX_MAIL = f"示例：\n```text\n──── From: ORCA:ITEMS ────\nSubject: Your owner updated (item #80)\n{DIVIDER}"


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


class _FakePgConnection:
    """Minimal PostgreSQL connection stand-in verifying %s SQL & memory.mem_entries schema."""

    def __init__(self, rows: list[dict[str, str]]) -> None:
        self._sulde_target = SimpleNamespace(backend="postgres")
        self._rows, self.queries = list(rows), []

    def execute(self, sql: str, params=()):
        self.queries.append((sql, tuple(params)))
        return SimpleNamespace(fetchall=lambda: list(self._rows))


class TestP11BoxMailHygieneAndRecallFilter(unittest.TestCase):
    def test_orca_status_mail_full_strip_and_zero_false_triggers(self) -> None:
        long_header = f"──── From: ORCA:{'ITEM_' * 26} ────\nSubject: Your owner updated (item #81)\n{DIVIDER}"
        self.assertGreater(len(long_header.splitlines()[0]), 128)
        for pred in (he.starts_with_orca_box_mail, he.starts_with_orca_status_mail, he.starts_with_orca_header, he.starts_with_host_envelope):
            self.assertTrue(pred(long_header))

        cases = (("standard", ORCA_ITEMS_MAIL), ("glued", ORCA_ITEMS_GLUED), ("truncated_4k", ORCA_ITEMS_TRUNCATED_4K), ("ascii_dash", ORCA_ITEMS_MAIL.replace("─", "-")), ("long_256", long_header))
        for name, sample in cases:
            with self.subTest(case=name):
                self.assertEqual(he.strip_host_envelope(sample), "")
                self.assertFalse(pt.classify_prompt(sample).should_emit)
                self.assertEqual(EXEC_METHOD.diagnostic_hint(sample, interactive=True), "")
                self.assertTrue(PROMPT_NOISE.is_trivial_recall_prompt(sample) and PROMPT_NOISE.is_recall_noise(sample))
                res = HYGIENE.sanitize_for_ingest(sample, "user")
                self.assertEqual((res["keep"], res["content"], res["cleaned_hash"]), (False, "", ""))
                self.assertTrue(HYGIENE.is_legacy_polluted_row(sample, "user") and HYGIENE.is_legacy_polluted_row(sample, "assistant"))

        self.assertEqual(he.strip_host_envelope(f"──── From: ORCA:ITEMS ────\nSubject: Your owner updated\n{DIVIDER}/plan"), "/plan")
        self.assertEqual(he.strip_host_envelope(f"真实业务提问\n\n{ORCA_ITEMS_MAIL}"), "真实业务提问")

    def test_term_handoff_preserves_inner_body_and_protects_fences_and_prose(self) -> None:
        self.assertTrue(he.starts_with_orca_box_mail(TERM_HANDOFF_MAIL))
        self.assertFalse(he.starts_with_orca_status_mail(TERM_HANDOFF_MAIL))
        self.assertEqual(he.strip_host_envelope(TERM_HANDOFF_MAIL), TERM_BODY)
        self.assertEqual(he.strip_host_envelope(f"──── From: TERM_demo_0001 (handoff) ────\n{TERM_BODY}\n[Payload: {{\"k\":1}}]\n{DIVIDER}/plan"), f"{TERM_BODY}\n/plan")
        self.assertEqual(he.strip_host_envelope(f"──── From: TERM_demo_0001 (status) ────\n{TERM_BODY}\n[Reply: orca orchestration reply --to term_demo_0001]"), TERM_BODY)
        self.assertEqual(he.strip_host_envelope(f"用户前置说明\n\n{TERM_HANDOFF_MAIL}"), f"用户前置说明\n\n{TERM_BODY}")

        self.assertEqual(HYGIENE.strip_ingest_envelopes(TERM_HANDOFF_MAIL), (TERM_BODY, ["orca_box_mail"]))
        res = HYGIENE.sanitize_for_ingest(TERM_HANDOFF_MAIL, "user")
        expected_hash = hashlib.sha256(" ".join(TERM_BODY.split()).encode("utf-8")).hexdigest()
        self.assertEqual((res["keep"], res["content"], res["cleaned_hash"]), (True, TERM_BODY, expected_hash))
        self.assertEqual(HYGIENE.new_hygiene_stats(), {"stripped": 0, "skipped_by_reason": {}})

        interior = "解释为什么日志出现 ──── From: ORCA:ITEMS ──── 与 ──── From: TERM_demo_0001 ──── 标记"
        for preserved in (FENCED_BOX_MAIL, UNCLOSED_FENCE_BOX_MAIL, interior):
            with self.subTest(preserved=preserved[:32]):
                self.assertEqual(he.strip_host_envelope(preserved), preserved)
                self.assertEqual(HYGIENE.strip_ingest_envelopes(preserved), (preserved, []))
                self.assertFalse(HYGIENE.is_legacy_polluted_row(preserved, "user"))

    def test_b14_1_orca_restart_header_strip_and_fence_preservation(self) -> None:
        restart = "Orca restarted. Resume the original unfinished user task with existing commitments and authorization. Check what's completed or still running before repeating actions. Recover needed interrupted work, re-ask only necessary unanswered questions, and continue until done or genuinely blocked."
        self.assertTrue(len(restart) == 290 and he.starts_with_orca_header(restart) and he.starts_with_host_envelope(restart))
        body, fenced, unclosed, interior = "继续排查 SQLite 锁竞争问题，保留原样格式。", f"说明：\n````text\n{restart}\n````\n正文保留", f"示例：\n```text\n{restart}", f"日志提到 {restart} 不应被误删。"
        cases = (("standalone", restart, "", False), ("glued", f"[Orca: active chats open.]{restart}", "", False), ("lead_nl", f"{restart}\n\n{body}", body, True), ("lead_inline", f"{restart} {body}", body, True), ("trailing", f"{body}\n{restart}", body, True), ("fenced", fenced, fenced, True), ("unclosed_fence", unclosed, unclosed, True), ("interior", interior, interior, True))
        for name, sample, expected, keep in cases:
            with self.subTest(case=name):
                self.assertEqual(he.strip_host_envelope(sample), expected)
                res = HYGIENE.sanitize_for_ingest(sample, "user")
                self.assertEqual((res["keep"], res["content"]), (keep, expected))
                if not keep:
                    self.assertTrue(HYGIENE.is_legacy_polluted_row(sample, "user") and PROMPT_NOISE.is_recall_noise(sample))
        kept, dropped = MEM_FILTER.filter_self_echo_candidates("排查其他模块", [{"id": 1, "role": "user", "content": restart}, {"id": 2, "role": "user", "content": f"[Orca: x]{restart}"}, {"id": 3, "role": "user", "content": fenced}])
        self.assertEqual(([c["id"] for c in kept], dropped), ([3], 2))
        self.assertEqual((PROMPT_NOISE._fallback_strip_host_envelope(restart), PROMPT_NOISE._fallback_strip_host_envelope(f"[Orca: x]{restart}\n{body}")), ("", body))
        self.assertFalse(HYGIENE.is_legacy_polluted_row(fenced, "user"))

    def test_hygiene_window_zero_io_and_recall_filter_dedup_and_formatting(self) -> None:
        self.assertTrue(HYGIENE.is_within_dedup_window("2026-12-08T10:00:00Z", "2026-12-08T18:30:00+08:00"))
        self.assertFalse(HYGIENE.is_within_dedup_window("2026-12-08T10:00:00Z", "2026-12-08T10:30:01Z"))
        self.assertFalse(HYGIENE.is_within_dedup_window("invalid", "2026-12-08T10:00:00Z"))
        self.assertFalse(HYGIENE.is_within_dedup_window("2026-12-08T10:00:00Z", "2026-12-08T10:00:00Z", window_seconds=-1))

        audit_code = (
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('b14_mih', {str(ROOT / 'tools/kb-index/memory_ingest_hygiene.py')!r})\n"
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
            "def _audit(ev, _a):\n"
            "    if ev in {'open','os.scandir','subprocess.Popen','os.mkdir','os.remove','os.rename'}: raise AssertionError('io:' + ev)\n"
            "sys.addaudithook(_audit)\n"
            "assert mod.compute_cleaned_hash('──── From: ORCA:ITEMS ────\\nSubject: Your owner updated') == ''\n"
            "assert len(mod.compute_cleaned_hash('──── From: TERM_x (handoff) ────\\nReal body')) == 64\n"
            "assert mod.is_within_dedup_window('2026-12-08T00:00:00Z', '2026-12-08T00:10:00Z') is True\n"
            "assert mod.match_recent_cleaned_duplicate(project='p', role='user', content='a'*45, ts='2026-12-08T00:10:00Z', batch_cache={}, recent_hashes=mod.index_recent_user_hashes([('2026-12-08T00:00:00Z', 'a'*45)]))[0] is True\n"
            "print('AUDIT_ZERO_IO_OK')\n"
        )
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run([sys.executable, "-B", "-c", audit_code], env=env, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "AUDIT_ZERO_IO_OK"), proc.stderr)

        dup_fact = "架构结论: Windows 下 SQLite 读锁需显式设置 busy_timeout=5000 与独立只读连接。"
        clean_user = "新入库的无外框用户业务正文: 已完成只读工具分类白名单验证并记录依据。"
        cands = [
            {"id": 1, "role": "user", "content": ORCA_ITEMS_MAIL},
            {"id": 2, "role": "assistant", "content": ORCA_ITEMS_TRUNCATED_4K},
            {"id": 3, "role": "user", "content": TERM_HANDOFF_MAIL},
            {"id": 4, "role": "assistant", "content": TERM_HANDOFF_MAIL, "source_host": "agy", "ts": "2026-12-08T08:00:00Z", "project": "demo"},
            {"id": 5, "role": "user", "content": clean_user},
            {"id": 6, "role": "assistant", "content": f"[Orca: active chats]\n\n{dup_fact}"},
            {"id": 7, "role": "assistant", "content": f"  {dup_fact}  "},
            {"id": 8, "role": "summary", "content": dup_fact},
            {"id": 9, "role": "summary", "content": dup_fact},
        ]
        kept, dropped = MEM_FILTER.filter_self_echo_candidates("查询不同主题的配置项", cands)
        self.assertEqual(([c["id"] for c in kept], dropped), ([4, 5, 6, 8, 9], 4))
        formatted = MEM_FILTER.format_recalled_item(cands[3], relation="related")
        self.assertIn("Audit Summary (run-demo-01)", formatted)
        self.assertNotIn("From: TERM_", formatted)
        self.assertNotIn("[Payload:", formatted)


class TestP11DualBackendDedupAndHealthContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-b14-dedup-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.kb_home, self.workspace = self.root / "kb", self.root / "demo"
        self.kb_home.mkdir()
        self.workspace.mkdir()
        self.db_path = MEMORY.initialize(self.kb_home / "memory.db")
        self.body = "排查多副本并发写入导致 SQLite 锁死问题，已确认需要保持只读连接隔离与幂等去重。"

    def test_sqlite_dedup_in_mem_capture_agy_harvest_and_clean_health_log(self) -> None:
        body_ws = self.body.replace(" ", "  ")
        transcript = self.root / "brain/conv-dedup-1/.system_generated/logs/transcript.jsonl"
        rows = [
            {"step_index": 1, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T10:00:00Z", "content": f"<USER_REQUEST>[Orca: active]\n\n{self.body}</USER_REQUEST>"},
            {"step_index": 2, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T10:15:00Z", "content": f"<USER_REQUEST>{body_ws}</USER_REQUEST>"},
            {"step_index": 3, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T10:45:00Z", "content": f"<USER_REQUEST>{body_ws}</USER_REQUEST>"},
            {"step_index": 4, "type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-12-08T10:46:00Z", "content": f"<USER_REQUEST>{ORCA_ITEMS_MAIL}</USER_REQUEST>"},
        ]
        _write_lf(transcript, "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n")

        ins = MEM_CAPTURE.run({"client": "agy", "session_id": "conv-dedup-1", "cwd": str(self.workspace), "transcript_path": str(transcript), "prompt": ORCA_ITEMS_MAIL}, home=self.kb_home, include_user_from_transcript=True)
        self.assertEqual(ins, 2)
        health_path = self.kb_home / "mem-adoption-health.jsonl"
        if health_path.is_file():
            src = EVENT_OBSERVER.EventSource(kind="memory_adoption_health", name="mem-adoption-health", path=health_path, format="jsonl")
            for idx, line in enumerate(health_path.read_text(encoding="utf-8").splitlines(), start=1):
                if line.strip():
                    row = json.loads(line)
                    self.assertNotEqual(row.get("status"), "ingest_hygiene")
                    EVENT_OBSERVER.adapt_memory_adoption_health(row, src, idx)

        with mock.patch.object(MEM_CAPTURE, "datetime") as dt_mock:
            dt_mock.now.return_value = datetime(2026, 12, 8, 10, 50, 0, tzinfo=timezone.utc)
            dt_mock.fromisoformat = datetime.fromisoformat
            receipt: dict[str, object] = {}
            ins2 = MEM_CAPTURE.run({"client": "agy", "session_id": "conv-dedup-2", "cwd": str(self.workspace), "prompt": f"[Orca: active]\n\n{self.body}"}, home=self.kb_home, hygiene_out=receipt)
        self.assertEqual((ins2, receipt.get("dedup_30m_skipped")), (0, 1))
        self.assertNotIn("recent_cleaned_duplicate", receipt["skipped_by_reason"])

        db2 = MEMORY.initialize(self.root / "kb2/memory.db")
        summary = AGY_HARVEST.harvest(roots=[self.root / "brain"], days=0, db_path=db2, state_path=self.root / "kb2/state.json", kb_dir=self.root / "kb2")
        self.assertEqual((summary["entries_inserted"], summary["ingest_hygiene"].get("dedup_30m_skipped")), (2, 1))
        self.assertNotIn("recent_cleaned_duplicate", summary["ingest_hygiene"]["skipped_by_reason"])

    def test_postgres_branch_uses_pg_schema_and_percent_s_placeholder(self) -> None:
        pg_conn = _FakePgConnection([{"ts": "2026-12-08T10:00:00Z", "content": f"[Orca: x]\n\n{self.body}"}])
        is_dup, digest = MEM_CAPTURE.is_recent_cleaned_duplicate(pg_conn, MEMORY, project="demo", role="user", content=self.body, ts="2026-12-08T10:20:00Z", batch_cache={}, db_cache={})
        self.assertTrue(is_dup and len(digest) == 64 and len(pg_conn.queries) == 1)
        sql, params = pg_conn.queries[0]
        self.assertTrue("memory.mem_entries" in sql and "%s" in sql and "?" not in sql and params == ("demo",))


class TestP12ReadonlyPostInvocationClassification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-b14-p12-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home, self.workspace = self.root / "state", self.root / "repo"
        self.workspace.mkdir()
        self.base = {"client": "agy", "cwd": str(self.workspace), "session_id": "sess-p12", "task_id": "task-p12", "task_version": "rev-1", "tool_response": {"isError": True}}

    def test_classify_tool_side_effect_allowlist_and_fail_closed_matrix(self) -> None:
        ro = (
            {"tool_name": "read_file"}, {"tool_name": "Read"}, {"tool_name": "kb_search"}, {"tool_name": "kb_get"},
            {"tool_name": "memory_search"}, {"raw_tool_name": "default_api:read_file", "tool_name": "Read"},
            {"raw_tool_name": "mcp__sulde-kb__kb_search"}, {"toolName": "mcp__sulde__memory_graph"}, {"tool_name": "sulde-kb:engineering_query"},
        )
        for p in ro:
            with self.subTest(readonly=p):
                self.assertEqual(DELIVERY.classify_tool_side_effect(p), "readonly")
        mut = (
            {"tool_name": "Edit"}, {"tool_name": "Write"}, {"tool_name": "Bash"}, {"tool_name": "run_command"}, {"tool_name": "exec_command"},
            {"tool_name": "engineering_record"}, {"tool_name": "mcp__sulde-kb__engineering_record"}, {"tool_name": "mcp__sulde-kb__kb_ingest"},
            {"tool_name": "mcp__sulde-kb__memory_annotate"}, {"tool_name": "mcp__unknown__kb_search"},
            {"raw_tool_name": "Edit", "tool_name": "read_file"}, {"raw_tool_name": "read_file", "tool_name": "Edit"}, {}, None,
        )
        for p in mut:
            with self.subTest(mutating=p):
                self.assertEqual(DELIVERY.classify_tool_side_effect(p), "mutating_or_unknown")

    def test_prepare_footer_backlog_guard_unavailable_fallback_and_shell_boundary(self) -> None:
        for idx, extra in enumerate(({"tool_name": "read_file"}, {"raw_tool_name": "default_api:read_file", "tool_name": "Read"}, {"raw_tool_name": "mcp__sulde-kb__kb_search"}, {"tool_name": "memory_search"})):
            with self.subTest(ro=extra):
                res = DELIVERY.prepare("PostToolUse", {**self.base, "session_id": f"ro-{idx}", "call_id": f"call-ro-{idx}", **extra}, home=self.home)
                self.assertFalse(res["business_authority"])
                self.assertIn("[Sulde 问题提示；", res["context"])
                self.assertIn("不改变执行权限]", res["context"])
                self.assertIn("只读调用未产生写入副作用", res["context"])
                self.assertNotIn("不要盲目重放写入", res["context"])

        for idx, extra in enumerate(({"tool_name": "Edit"}, {"tool_name": "run_command", "tool_response": {"exit_code": 2}}, {"tool_name": "exec_command", "tool_response": {"exit_code": 1}}, {"tool_name": "mcp__sulde-kb__engineering_record"}, {"tool_name": "mcp__unknown__query"})):
            with self.subTest(mut=extra):
                res = DELIVERY.prepare("PostToolUse", {**self.base, "session_id": f"mut-{idx}", "call_id": f"call-mut-{idx}", **extra}, home=self.home)
                self.assertFalse(res["business_authority"])
                self.assertIn("不要盲目重放写入", res["context"])
                self.assertNotIn("只读调用未产生写入副作用", res["context"])

        bp = {**self.base, "session_id": "backlog-sess", "call_id": "call-write-1", "tool_name": "Edit"}
        DELIVERY.prepare("PostToolUse", bp, home=self.home)
        res_bl = DELIVERY.prepare("PostToolUse", {**bp, "call_id": "call-read-2", "tool_name": "read_file"}, home=self.home)
        self.assertIn("不要盲目重放写入", res_bl["context"])
        self.assertNotIn("只读调用未产生写入副作用", res_bl["context"])

        with mock.patch.object(TASK_ISSUES, "record_tool_failure", side_effect=OSError("locked")), redirect_stderr(io.StringIO()):
            ro_u = DELIVERY.prepare("PostToolUse", {**self.base, "call_id": "u-ro", "tool_name": "kb_get"}, home=self.home, core=TASK_ISSUES)
            mut_u = DELIVERY.prepare("PostToolUse", {**self.base, "call_id": "u-mut", "tool_name": "Edit"}, home=self.home, core=TASK_ISSUES)
        self.assertIn("只读调用未产生写入副作用，请核对路径或参数后再读取。", ro_u["context"])
        self.assertNotIn("不要盲目重放写入", ro_u["context"])
        self.assertIn("不要盲目重放写入", mut_u["context"])
        self.assertIsNone(DELIVERY.failure_signal("PostToolUse", {"tool_name": "run_command", "tool_response": "exit_code: 1"}))


if __name__ == "__main__":
    unittest.main()
